"""Async client for the remote Powershop NZ API."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from dateutil.relativedelta import relativedelta
import logging
import socket
from typing import Any, TypedDict, cast
import uuid
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    FIREBASE_API_KEY,
    FIREBASE_REFRESH_URL,
    FIREBASE_SIGN_IN_URL,
    EMAIL_CONNECTOR_URL,
    OTP_VALIDATOR_URL,
    API_URL,
)

_LOGGER = logging.getLogger(__name__)
TIMEZONE = ZoneInfo("Pacific/Auckland")


class TokenResult(TypedDict):
    """Authentication token response."""

    id_token: str
    refresh_token: str


class MeterPoint(TypedDict):
    """Meter point belonging to a property."""

    id: str
    market_identifier: str


class PropertyInfo(TypedDict):
    """Property returned by the API."""

    property_id: str
    account_id: str
    address: str
    meter_points: list[MeterPoint]


class RateInfo(TypedDict):
    """Rate returned by the API."""

    name: str
    type: str | None
    rate: float


class RateType(TypedDict):
    """Time-of-use rate type returned by the API."""

    name: str
    bucket: str
    rate: float


class Powerpack(TypedDict):
    """Powerpack returned by the API."""

    id: str
    name: str
    availableFrom: str
    purchasedAt: str
    purchaseCost: float
    ratio: float
    balance: float


class UsageResult(TypedDict):
    """Usage data and the latest billing date."""

    usage: dict[str, float]
    last_usage_date: str | None


class BillingDateSection(TypedDict):
    """Billing dates in datetime and string form."""

    datetime: dict[str, datetime]
    string: dict[str, str]


class BillingDates(TypedDict):
    """Current and previous billing dates."""

    current: BillingDateSection
    previous: BillingDateSection

QUERY_ACCOUNTS = """
    fragment AccountBalanceFragment on AccountType {
        balance(includeAllLedgers: true)
    }

    query accountsList($allowedBrandCodes: [BrandChoices]) {
        viewer {
            accounts(allowedBrandCodes: $allowedBrandCodes) {
            number
            status
            billingName
            ledgers {
                number
                ledgerType
            }
            ... on AccountType {
                id
                overdueBalance
                billingOptions {
                  nextBillingDate
                  currentBillingPeriodStartDate
                  currentBillingPeriodEndDate
                }
              
                properties {
                    id
                    address                  
                    meterPoints {
                        id
                        marketIdentifier
                        activeAgreement {
                            displayName
                            ruralPartner
                            ruralPartnerMemberId
                            }
                        }
                    }
                    ...AccountBalanceFragment
                }
            }
        }
    }
"""

QUERY_BILLING_DATES = """
query Account($accountNumber: String!) {
  account(accountNumber: $accountNumber) {
    billingOptions {
      nextBillingDate
      currentBillingPeriodStartDate
      currentBillingPeriodEndDate
    }
  }
}

"""

QUERY_CHARGING_PERIODS = """
query GetBillingPeriods($accountNumber: String!) {
  account(accountNumber: $accountNumber) {
    id
    agreements {
      id
      isActive
      chargingPeriods(first: 2) {
        edges {
          node {
            fromDate
            toDate
            isReversed
          }
        }
      }
    }
  }
}
"""

QUERY_POWERPACK_BALANCES = """
query VouchersBalanceDetail($accountNumber: ID!) {
    vouchersBalanceDetail(accountNumber: $accountNumber) {
        redeemableToday
        redeemableInFuture
    }
}

"""

QUERY_RATES = """
    query GetAccountPropertyAgreements($accountNumber: String!, $propertyId: ID!) {
    account(accountNumber: $accountNumber) {
        id
        property(id: $propertyId) {
        id
        address
        meterPoints {
            id
            marketIdentifier
            networkHistory(first: 1) {
            edges {
                node {
                distributor {
                    code
                }
                }
            }
            }
            activeAgreement {
            ...AgreementFields
            }
            registers {
            identifier
            activeFrom
            activeTo
            }
        }
        }
    }
    }

    fragment AgreementFields on Agreement {
    displayName
    description
    validFrom
    validTo
    ruralPartner
    rates {
        label
        displayLabel
        hasDiscount
        rateIncludingTax
        formattedRateExcludingTax
        formattedRateExcludingTaxIncludingDiscount
        formattedRateIncludingTax
        formattedRateIncludingTaxIncludingDiscount
        bandCategory
        unitType
        touBucketName
    }
    timeOfUseSchemes {
        timeslots {
        timeslot
        activeFrom
        activeTo
        weekdays
        weekends
        saturdays
        sundays
        season {
            name
            startDay
            startMonth
            endDay
            endMonth
        }
        }
    }
    }
"""

QUERY_POWERPACKS = """
    query vouchersForAccount(
        $accountNumber: ID!
        $after: String
    ) {
    vouchersForAccount(
        accountNumber: $accountNumber
        redeemableOnly: true
        first: 20
        after: $after
        availableFromDate: "1970-01-01"
    ) {
        edgeCount
        edges {
        node {
            id
            displayName
            availableFrom
            purchasedAt
            voucherValue
            balance
            charge {
            grossAmount
            reason
            note
            displayNote
            }
            redemptions {
            claimedAt
            credit {
                grossAmount
            }
            }
        }
        }
        pageInfo {
        hasNextPage
        endCursor
        }
    }
    }
"""

QUERY_USAGE = """
    fragment MeasurementFields on MeasurementConnection {
    pageInfo {
        hasNextPage
        hasPreviousPage
        startCursor
        endCursor
    }
    totalCount
    edgeCount
    edges {
        node {
        value
        ... on IntervalMeasurementType {
            startAt
            endAt
        }
        }
    }
    }

    query measurements(
    $accountNumber: String!,
    $propertyId: ID!,
    $after: String,
    $startOn: Date,
    ) {
    account(accountNumber: $accountNumber) {
        id
        property(id: $propertyId) {
        id
        measurements(
            after: $after
            first: 100
            startOn: $startOn
            timezone: "Pacific/Auckland"
            utilityFilters: [{
            electricityFilters: {
                readingDirection: CONSUMPTION,
                readingQuality: ACTUAL,
                readingFrequencyType: THIRTY_MIN_INTERVAL
            }
            }]
        ) {
            ... on MeasurementConnection {
            ...MeasurementFields
            }
        }
        }
    }
    }
"""

class AuthError(Exception):
    """Raised when authentication fails (generic)."""

class RefreshTokenInvalidError(AuthError):
    """Refresh token is invalid or has been revoked."""    

class OTPError(Exception):
    """Raised when OTP verification fails."""

class PowershopApiClient:
    """Small client for the endpoint polled by the coordinator."""

    def __init__(
        self,
        refresh_token: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None
        self.refresh_token: str | None = refresh_token
        self._id_token: str | None = None
        self._id_token_expiry: datetime | None = None

    async def _connect(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=30)
            self._session = aiohttp.ClientSession(timeout=timeout)
            self._owns_session = True
        return self._session

    async def disconnect(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()


    def _time_to_slot(self, value: str) -> int:
        """Convert HH:MM:SS into a 30-minute slot number (0..47)."""
        hour, minute, _ = map(int, value.split(":"))
        return hour * 2 + minute // 30

    async def _get_tokens_from_custom_token(self, custom_token: str) -> TokenResult:

        attempts = 5
        attempt = 0
        while True:
            attempt += 1
            try:
                session: aiohttp.ClientSession = await self._connect()
                async with session.post(
                    f"{FIREBASE_SIGN_IN_URL}?key={FIREBASE_API_KEY}",
                    json={"token": custom_token, "returnSecureToken": True},
                ) as resp:
                    data: dict[str, Any] = await resp.json()
                    if not resp.ok:
                        raise AuthError(f"Can't get new id token: {data}")
                    id_token = data["idToken"]
                    refresh_token = data["refreshToken"]
                    expires_in = int(data.get("expiresIn", 3600))

                self._id_token = id_token
                self.refresh_token = refresh_token
                self._id_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in - 60)
                _LOGGER.debug("Received a new ID token")
                return {"id_token": id_token, "refresh_token": refresh_token}
            except:
                if attempt == attempts:
                    _LOGGER.error(
                        "Getting tokens failed  after %s attempts", attempts
                    )
                    raise TimeoutError(
                        f"Getting tokens failed after {attempts} attempts"
                    ) from err
                _LOGGER.warning(
                    "Getting tokens failed (attempt %s/%s); retrying in 3 seconds",
                    attempt,
                    attempts,
                )
                await asyncio.sleep(3)
                
    async def _refresh_id_token(self) -> None:

        if not self.refresh_token:
            raise AuthError("No refresh token")
        
        attempts = 5
        attempt = 0
        while True:
            attempt += 1
            try:

                session: aiohttp.ClientSession = await self._connect()
                
                async with session.post(
                        f"{FIREBASE_REFRESH_URL}?key={FIREBASE_API_KEY}",
                        data={
                            "grant_type": "refresh_token",
                            "refresh_token": self.refresh_token,
                        },
                        headers={
                            "content-type": "application/x-www-form-urlencoded",
                        },        
                    ) as resp:
                    data: dict[str, Any] = await resp.json()
                    if not resp.ok:
                        error: dict[str, Any] = data.get("error", {})
                        error_code: str | None = error.get("message")

                        if error_code in (
                            "TOKEN_EXPIRED",
                            "INVALID_REFRESH_TOKEN",
                        ):
                            raise RefreshTokenInvalidError(
                                f"Refresh token rejected: {data}"
                            )

                        raise AuthError(f"Token refresh failed: {data}")
                        
                    self._id_token = data["id_token"]
                    self.refresh_token = data["refresh_token"]
                    expires_in = int(data.get("expires_in", 3600))
                    self._id_token_expiry = datetime.now(UTC) + timedelta(seconds=expires_in - 60)
                    _LOGGER.debug("Refreshed ID token")
                    return
            except:
                if attempt == attempts:
                    _LOGGER.error(
                        "Refresh id token failed after %s attempts", attempts
                    )
                    raise TimeoutError(
                        f"Refresh id token failed after {attempts} attempts"
                    ) from err
                _LOGGER.warning(
                    "Refresh id token failed (attempt %s/%s); retrying in 3 seconds",
                    attempt,
                    attempts,
                )
                await asyncio.sleep(3)

    async def _get_current_token(self) -> str:
        if (
            self._id_token is None
            or self._id_token_expiry is None
            or datetime.now(UTC) >= self._id_token_expiry
        ):
            _LOGGER.debug("Refreshing ID token")
            await self._refresh_id_token()
        if self._id_token is None:
            raise AuthError("ID token refresh returned no token")
        return self._id_token

    async def send_otp(self, email: str) -> str:

        journey_id = str(uuid.uuid4())
        attempts = 5
        attempt = 0
        while True:
            attempt += 1
            try:
                session: aiohttp.ClientSession = await self._connect()
                payload: dict[str, str | bool] = {
                    "email": email,
                    "brand": "powershop",
                    "redirectUrl": "https://app.powershop.nz",
                    "journeyId": journey_id,
                    "otpEnabled": True,
                }
                async with session.post(
                    EMAIL_CONNECTOR_URL,
                    json=payload,
                    headers={"content-type": "application/json", "X-Client-Platform": "web"},
                ) as resp:
                    if resp.status == 404:
                        raise AuthError("Powershop account not found")
                    if not resp.ok:
                        raise AuthError(f"Failed to send OTP: HTTP {resp.status}")
                return journey_id
            except:
                if attempt == attempts:
                    _LOGGER.error(
                        "OTP send failed after %s attempts", attempts
                    )
                    raise TimeoutError(
                        f"OTP send failed after {attempts} attempts"
                    ) from err
                _LOGGER.warning(
                    "OTP send failed(attempt %s/%s); retrying in 3 seconds",
                    attempt,
                    attempts,
                )
                await asyncio.sleep(3)


    async def verify_otp(self, email: str, otp: str, journey_id: str) -> TokenResult:

        _LOGGER.debug("verify otp start")
        attempts = 5
        attempt = 0
        while True:
            attempt += 1
            try:
                session: aiohttp.ClientSession = await self._connect()
                payload: dict[str, str] = {
                    "email": email,
                    "otp": otp,
                    "brand": "powershop",
                    "journeyId": journey_id,
                }
                async with session.post(
                    OTP_VALIDATOR_URL,
                    json=payload,
                    headers={"content-type": "application/json", "X-Client-Platform": "web"},
                ) as resp:
                    data: dict[str, Any] = await resp.json()
                    if not resp.ok:
                        _LOGGER.debug("OTP Failed")
                        raise OTPError(data.get("error", "OTP verification failed"))
                    custom_token: str | None = data.get("customToken")
                    if not custom_token:
                        _LOGGER.debug("no OTP token returned")
                        raise OTPError("No custom token returned by OTP validator")

                _LOGGER.debug("OTP token returned ok")
                return await self._get_tokens_from_custom_token(custom_token)
            except:
                if attempt == attempts:
                    _LOGGER.error(
                        "OTP validation failed after %s attempts", attempts
                    )
                    raise TimeoutError(
                        f"OTP validation failed after {attempts} attempts"
                    ) from err
                _LOGGER.warning(
                    "OTP validation failed (attempt %s/%s); retrying in 3 seconds",
                    attempt,
                    attempts,
                )
                await asyncio.sleep(3)


    def _billing_day_start(self, timestamp: str | None) -> str | None:
        if timestamp is None:
            return None

        dt: datetime = datetime.fromisoformat(timestamp)

        if dt.time() == datetime.min.time():
            start = dt
        else:
            start = (dt - timedelta(days=1)).replace(
                hour=0,
                minute=0,
                second=0,
                microsecond=0,
            )
        return start.strftime("%Y-%m-%d")

    async def _run_query(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:

        payload: dict[str, Any] = {"query": query}
        if variables:
            payload["variables"] = variables
        # _LOGGER.debug(f"payload: \n {payload}")
        attempts = 5
        attempt = 0
        while True:
            attempt += 1
            try:
                id_token: str = await self._get_current_token()
                session: aiohttp.ClientSession = await self._connect()
                async with session.post(
                    API_URL,
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {id_token}",
                        "content-type": "application/json",
                    },
                ) as resp:
                    body: str = await resp.text()
                    if not resp.ok:
                        _LOGGER.error(f"GraphQL {resp.status}:  {body}" )
                        raise ValueError(f"GraphQL HTTP {resp.status}: {body[:500]}")
                    data: dict[str, Any] = await resp.json(content_type=None)
                if "errors" in data:
                    _LOGGER.warning("GraphQL errors: %s", data["errors"])
                    raise ValueError(data["errors"][0].get("message", "GraphQL error"))
                # _LOGGER.debug(f"GraphQL data: {body}")
                return cast(dict[str, Any], data.get("data", {}))
            except:
                if attempt == attempts:
                    _LOGGER.error(
                        "GraphQL error after %s attempts", attempts
                    )
                    raise TimeoutError(
                        f"GraphQL error after {attempts} attempts"
                    ) from err
                _LOGGER.warning(
                    "GraphQL error (attempt %s/%s); retrying in 3 seconds",
                    attempt,
                    attempts,
                )
                await asyncio.sleep(3)

    async def get_properties(self) -> list[PropertyInfo]:
        accounts: dict[str, Any] = await self._run_query(
            QUERY_ACCOUNTS
        )
        properties: list[PropertyInfo] = []
        viewer = accounts.get("viewer") or {}
        for account in viewer.get("accounts") or []:
            # _LOGGER.debug(f"account: {account}")
            for property_data in account.get("properties") or []:
                # _LOGGER.debug("property: %s", property_data)
                meter_points: list[MeterPoint] = []
                for meter_point in property_data.get("meterPoints") or []:
                    meter_points.append({"id": meter_point["id"], "market_identifier": meter_point["marketIdentifier"]})
                properties.append({
                    "property_id": property_data["id"],
                    "account_id": account.get("number"),
                    "address": " ".join(property_data["address"].lower().title().splitlines()),
                    "meter_points": meter_points 
                })
        _LOGGER.debug(f"got list of properties: {properties}")
        return properties


    async def get_rate_types(
        self, account_id: str, property_id: str
    ) -> dict[str, RateType]:
        rates_data: dict[str, Any] = await self._run_query(
            QUERY_RATES, {"accountNumber": account_id, "propertyId": property_id}
        )
        rate_types: dict[str, RateType] = {}
        account = rates_data.get("account") or {}
        property_data = account.get("property") or {}
        meter_points = property_data.get("meterPoints") or []
        if not meter_points or len(meter_points) == 0: 
            _LOGGER.warning("Can not find any meters")
            return {}
        active_agreement = meter_points[0].get("activeAgreement") or {}
        rates = active_agreement.get("rates") or []
        # rates = [{'label': 'OTPO_8|1A_DAILY', 'displayLabel': 'Daily Charge', 'hasDiscount': False, 'rateIncludingTax': '397.56000', 'formattedRateExcludingTax': '$3.9756', 'formattedRateExcludingTaxIncludingDiscount': '$3.9756', 'formattedRateIncludingTax': '$3.9756', 'formattedRateIncludingTaxIncludingDiscount': '$3.9756', 'bandCategory': 'STANDING_CHARGE', 'unitType': 'Days on supply', 'touBucketName': ''}, {'label': 'OTPO_8|1A_ANYTIME', 'displayLabel': 'Anytime', 'hasDiscount': False, 'rateIncludingTax': '32.27000', 'formattedRateExcludingTax': '$0.3227', 'formattedRateExcludingTaxIncludingDiscount': '$0.3227', 'formattedRateIncludingTax': '$0.3227', 'formattedRateIncludingTaxIncludingDiscount': '$0.3227', 'bandCategory': 'CONSUMPTION_CHARGE', 'unitType': 'Kilowatt-hours consumed', 'touBucketName': ''}]

        if not rates or len(rates) == 0:
            _LOGGER.warning("Can not find any rates")
            return {}
        for rate in rates:
            bucket = rate.get("touBucketName")
            display_label = rate.get("displayLabel")
            band_category = rate.get("bandCategory")
            if not display_label:
                continue
            if not bucket:
                if band_category == 'CONSUMPTION_CHARGE':
                    bucket = "DEFAULT"
                else:
                    continue

            key = display_label.replace(" ", "_").lower()
            rate_value = float(rate["rateIncludingTax"]) / 100
            existing_rate = rate_types.get(key)
            if existing_rate and (
                existing_rate["bucket"] != bucket
                or existing_rate["rate"] != rate_value
            ):
                _LOGGER.warning("Inconsistent rate data for %s", rate)
                continue

            rate_types[key] = {
                "name": display_label,
                "bucket": bucket,
                "rate": rate_value,
                "category": band_category
            }
        return rate_types

    async def get_rates(
        self, account_id: str, property_id: str
    ) -> dict[str, RateInfo]:
        rates_data: dict[str, Any] = await self._run_query(
            QUERY_RATES, {"accountNumber": account_id, "propertyId": property_id}
        )

        final_rates: dict[str, RateInfo] = {}
        account = rates_data.get("account") or {}
        property_data = account.get("property") or {}
        meter_points = property_data.get("meterPoints") or []
        if not meter_points or len(meter_points) == 0: 
            _LOGGER.warning("Can not find any meters")
            return {}
        active_agreement = meter_points[0].get("activeAgreement") or {}
        rates = active_agreement.get("rates") or []
        # rates = [{'label': 'OTPO_8|1A_DAILY', 'displayLabel': 'Daily Charge', 'hasDiscount': False, 'rateIncludingTax': '397.56000', 'formattedRateExcludingTax': '$3.9756', 'formattedRateExcludingTaxIncludingDiscount': '$3.9756', 'formattedRateIncludingTax': '$3.9756', 'formattedRateIncludingTaxIncludingDiscount': '$3.9756', 'bandCategory': 'STANDING_CHARGE', 'unitType': 'Days on supply', 'touBucketName': ''}, {'label': 'OTPO_8|1A_ANYTIME', 'displayLabel': 'Anytime', 'hasDiscount': False, 'rateIncludingTax': '32.27000', 'formattedRateExcludingTax': '$0.3227', 'formattedRateExcludingTaxIncludingDiscount': '$0.3227', 'formattedRateIncludingTax': '$0.3227', 'formattedRateIncludingTaxIncludingDiscount': '$0.3227', 'bandCategory': 'CONSUMPTION_CHARGE', 'unitType': 'Kilowatt-hours consumed', 'touBucketName': ''}]

        if not rates or len(rates) == 0:
            _LOGGER.warning("Can not find any rates")
            return {}
        _LOGGER.debug(f"rates: {rates}")
        for rate in rates:
                final_rates[rate.get("displayLabel").replace(" ", "_").lower()] = {
                    "name": rate.get("displayLabel"),
                    "type": rate.get("bandCategory"),
                    "rate": float(rate.get("rateIncludingTax"))/100,    #originally in cents
                }
        return final_rates

    async def get_powerpacks_balances(self, account_id: str) -> dict[str, Any]:
        balances_data: dict[str, Any] = await self._run_query(
            QUERY_POWERPACK_BALANCES, {"accountNumber": account_id}
        )        
        return {
            "powerpacks_available_balance": balances_data["vouchersBalanceDetail"]["redeemableToday"]/100,
            "powerpacks_future_balance": balances_data["vouchersBalanceDetail"]["redeemableInFuture"]/100,
            }

    async def get_powerpacks(self, account_id: str) -> list[Powerpack]:

        cursor: str | None = None
        powerpacks_data: list[Powerpack] = []
        while True:
            powerpacks_data_raw: dict[str, Any] = await self._run_query(
                QUERY_POWERPACKS, {"accountNumber": account_id, "after": cursor }
            )
            vouchers = powerpacks_data_raw.get("vouchersForAccount") or {}
            edges: list[dict[str, Any]] = vouchers.get("edges") or []
            if not edges or len(edges) == 0:
                break
            for node in edges:
                powerpacks_data.append(
                    {
                        "id": node["node"]["id"],
                        "name": node["node"]["displayName"],
                        "availableFrom": node["node"]["availableFrom"],
                        "purchasedAt": node["node"]["purchasedAt"],
                        "purchaseCost": float(node["node"]["voucherValue"])/100,
                        "ratio": float(node["node"]["charge"]["grossAmount"])/float(node["node"]["voucherValue"]),
                        "balance": float(node["node"]["balance"])/100,
                    }
                )
            page_info: dict[str, Any] = vouchers.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            next_cursor: str | None = page_info.get("endCursor")
            if not next_cursor or next_cursor == cursor:
                raise ValueError("Powerpacks pagination returned an invalid cursor")
            cursor = next_cursor
        
        # _LOGGER.debug(f"raw powerpacks data:{powerpacks_data}")
        return powerpacks_data
            

    async def get_rates_schedule(
        self, account_id: str, property_id: str
    ) -> list[list[str | None]]:

        rates_schedule: list[list[str | None]] = [[None] * 48 for _ in range(7)]

        rate_types: dict[str, Any] = await self.get_rate_types(account_id, property_id)
        buckets: dict[str, str] = {}

        _LOGGER.debug(f"rate_types: {rate_types}")    

        for rate_name, rate_type in rate_types.items():
            buckets[rate_type["bucket"]] = rate_name
        _LOGGER.debug(f"buckets: {buckets}")    
        
        rates_data: dict[str, Any] = await self._run_query(
            QUERY_RATES, {"accountNumber": account_id, "propertyId": property_id}
        )

        account = rates_data.get("account") or {}
        property_data = account.get("property") or {}
        meter_points = property_data.get("meterPoints") or []
        if not meter_points or len(meter_points) == 0: 
            _LOGGER.debug("no meter_points")
            return []
        active_agreement = meter_points[0].get("activeAgreement") or {}
        tous = active_agreement.get("timeOfUseSchemes") or []
        # tous = []
        if not tous or len(tous) == 0:
            _LOGGER.debug("no tous, generating a default set")
            tous = [
                {
                    "timeslots": [
                        {
                            "timeslot": "DEFAULT",
                            "activeFrom": "00:00:00",
                            "activeTo": "00:00:00",
                            "weekdays": True,
                            "weekends": True,
                            "saturdays": False,
                            "sundays": False,
                            "season": {
                                "name": "All year",
                                "startDay": 1,
                                "startMonth": 1,
                                "endDay": 1,
                                "endMonth": 1
                            }                            
                        }
                    ]
                }
            ]
        timeslots = tous[0].get("timeslots") or []
        _LOGGER.debug(f"timeslots: {timeslots}")
        if not timeslots or len(timeslots) == 0:
            _LOGGER.debug("no timeslots")
            return []
        
        for slot in timeslots:
            start = self._time_to_slot(slot["activeFrom"])
            end = self._time_to_slot(slot["activeTo"])

            if start == end:
                slots: range | list[int] = range(48)
            elif start < end:
                slots = range(start, end)
            else:
                slots = list(range(start, 48)) + list(range(end))

            if slot["weekdays"] and slot["weekends"]:
                weekdays: range | list[int] = range(7)
            elif slot["weekdays"]:
                weekdays: range | list[int] = range(5)
            elif slot["saturdays"]:
                weekdays = [5]
            elif slot["sundays"]:
                weekdays = [6]
            elif slot["weekends"]:
                weekdays = [5, 6]
            else:
                weekdays = []

            for weekday in weekdays:
                for half_hour in slots:
                    if rates_schedule[weekday][half_hour] is not None:
                        raise ValueError(
                            f"Overlapping timeslots: "
                            f"{rates_schedule[weekday][half_hour]} / {buckets[slot['timeslot']]}"
                        )

                    rates_schedule[weekday][half_hour] = buckets[slot["timeslot"]]

        return rates_schedule

    async def get_usage(
        self, account_id: str, property_id: str, start_on: str | None = None
    ) -> UsageResult:

        cursor: str | None = None
        usage_data: dict[str, float] = {}
        last_timestamp: str | None = None

        while True:
            usage_data_raw: dict[str, Any] = await self._run_query(
                QUERY_USAGE,
                {
                    "accountNumber": account_id,
                    "propertyId": property_id,
                    "after": cursor,
                    "startOn": start_on,
                },
            )
            account = usage_data_raw.get("account") or {}
            property_data = account.get("property") or {}
            measurements = property_data.get("measurements") or {}
            edges: list[dict[str, Any]] = measurements.get("edges") or []
            if not edges or len(edges) == 0:
                break
            for node in edges:
                usage_data[node["node"]["startAt"]] = float(node["node"]["value"])
                last_timestamp = node["node"]["endAt"]
            page_info: dict[str, Any] = measurements.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break
            next_cursor: str | None = page_info.get("endCursor")
            if not next_cursor or next_cursor == cursor:
                raise ValueError("Usage pagination returned an invalid cursor")
            cursor = next_cursor
        
        return {
            "usage": usage_data,
            "last_usage_date": self._billing_day_start(last_timestamp) if last_timestamp else self._billing_day_start(start_on)
        }

    async def get_billing_dates(self, account_id: str) -> BillingDates:
        billing_periods_data: dict[str, Any] = await self._run_query(
            QUERY_CHARGING_PERIODS, {"accountNumber": account_id}
        )        

        _LOGGER.debug(f"billing_periods_data: {billing_periods_data}")

        account = billing_periods_data.get("account") or {}
        agreement = account.get("agreements")[0] if account.get("agreements") else {}
        charging_periods = agreement.get("chargingPeriods", {}).get("edges", [])

        if not charging_periods or len(charging_periods) == 0:
            raise ValueError("No charging periods found for account")   
        
        # First charging period is the current one, second is the previous one
        current_period = charging_periods[0]["node"]
        previous_period = charging_periods[1]["node"] if len(charging_periods) > 1 else None 

        # _LOGGER.debug(f"current_period: {current_period}, previous_period: {previous_period}")


        current_start = datetime.fromisoformat(current_period["fromDate"]).replace(tzinfo=TIMEZONE, hour=0, minute=0, second=0) + relativedelta(days=1)
        current_end = datetime.fromisoformat(current_period["toDate"]).replace(tzinfo=TIMEZONE, hour=23, minute=59, second=59) - relativedelta(days=1)
        if current_end - current_start > timedelta(days=31):
            _LOGGER.warning("Current billing period is longer than 31 days, adjusting")
            if current_start + relativedelta(months=1) < datetime.now(TIMEZONE):
                _LOGGER.warning("Current billing period is more than a month in the past, adjusting to current month")
                current_start = (current_end - relativedelta(months=1) + relativedelta(days=1)).replace(hour=0, minute=0, second=0)
            else:
                current_end = current_start + relativedelta(month=1) - relativedelta(days=1).replace(hour=23, minute=59, second=59)
        next_billing_date = (current_end + relativedelta(days=1)).replace(hour=0, minute=0, second=0)

        #Previous period seems to be completely wrong, so just subtracting a month from the current one for now
        # previous_start = datetime.fromisoformat(previous_period["fromDate"]).replace(tzinfo=TIMEZONE, hour=0, minute=0, second=0) if previous_period else None
        # previous_end = datetime.fromisoformat(previous_period["toDate"]).replace(tzinfo=TIMEZONE, hour=23, minute=59, second=59) - relativedelta(days=1) if previous_period else None

        previous_start = current_start - relativedelta(months=1)
        previous_end = current_end - relativedelta(months=1)

        # _LOGGER.debug(f"current_start: {current_start}, current_end: {current_end}, next_billing_date: {next_billing_date}, previous_start: {previous_start}, previous_end: {previous_end}")
    
        return {
             "current": {
                "datetime": {
                    "next_billing_date": next_billing_date,
                    "billing_period_start_date": current_start,
                    "billing_period_end_date": current_end,
                },
                "string":{
                    "next_billing_date": next_billing_date.strftime("%Y-%m-%d"), 
                    "billing_period_start_date": current_start.strftime("%Y-%m-%d"),
                    "billing_period_end_date": current_end.strftime("%Y-%m-%d"),
                }
            },
             "previous": {
                "datetime": {
                    "billing_period_start_date": previous_start,
                    "billing_period_end_date": previous_end,
                },
                "string":{
                    "billing_period_start_date": previous_start.strftime("%Y-%m-%d"),
                    "billing_period_end_date": previous_end.strftime("%Y-%m-%d")
                }
            }
        }
