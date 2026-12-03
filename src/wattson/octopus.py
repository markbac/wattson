"""Octopus Energy client: Kraken token, smart device lookup and 10-second telemetry."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx

from . import api
from .models import Sample

log = logging.getLogger(__name__)
GRAPHQL = "/v1/graphql/"

TOKEN_Q = "mutation($k:String!){obtainKrakenToken(input:{APIKey:$k}){token}}"  # noqa: S105 - a query, not a secret
ACCOUNT_Q = """query($a:String!){account(accountNumber:$a){electricityAgreements(active:true){
  tariff{... on TariffType{tariffCode}}
  meterPoint{meters(includeInactive:false){smartDevices{deviceId}}}}}}"""
TELEMETRY_Q = """query($d:String!,$s:DateTime!,$e:DateTime!){
  smartMeterTelemetry(deviceId:$d,grouping:TEN_SECONDS,start:$s,end:$e){readAt demand}}"""

# Settled half-hourly readings with what Octopus charged for each.
MEASUREMENTS_Q = """query($a:String!,$s:DateTime!,$e:DateTime!,$c:String){account(accountNumber:$a){properties{
  measurements(first:1000,after:$c,startAt:$s,endAt:$e,utilityFilters:[{%s}]){
    pageInfo{hasNextPage endCursor}
    edges{node{value ... on IntervalMeasurementType{startAt}
      metaData{statistics{label type value costInclTax{estimatedAmount}}}}}}}}}"""
FILTERS = {
    "electricity": "electricityFilters:{readingFrequencyType:THIRTY_MIN_INTERVAL,readingDirection:CONSUMPTION}",
    "gas": "gasFilters:{readingFrequencyType:THIRTY_MIN_INTERVAL}",
}

CHUNK = timedelta(hours=2)


@dataclass(frozen=True, slots=True)
class HalfHour:
    """One settled half hour. Costs are pence including VAT; ``pence`` is None where Octopus gave none."""

    at: datetime
    kwh: float
    pence: float | None = None
    standing: float = 0.0
    ev_kwh: float = 0.0  # part of kwh that went into the car, on tariffs that price it separately
    ev_pence: float = 0.0


def _half_hour(node: dict) -> HalfHour:
    pence, standing, ev_kwh, ev_pence = None, 0.0, 0.0, 0.0
    for s in (node.get("metaData") or {}).get("statistics") or []:
        cost = float((s.get("costInclTax") or {}).get("estimatedAmount") or 0)
        if s.get("type") == "STANDING_CHARGE_COST":
            standing += cost
        elif s.get("type") == "CONSUMPTION_COST":
            pence = (pence or 0.0) + cost
            if (s.get("label") or "").startswith("EV "):
                ev_kwh += float(s.get("value") or 0)
                ev_pence += cost
    at = datetime.fromisoformat(node["startAt"]).astimezone(UTC)
    kwh = float(node["value"])
    return HalfHour(
        at,
        round(kwh, 4),
        None if pence is None else round(pence, 4),
        round(standing, 4),
        round(ev_kwh, 4),
        round(ev_pence, 4),
    )


class OctopusError(RuntimeError):
    pass


class Octopus:
    def __init__(self, api_key: str, account: str, client: httpx.Client | None = None):
        self._key = api_key
        self._account = account
        self._client = client or httpx.Client(timeout=30)
        self._token: str | None = None
        self._token_at = 0.0
        self.device_id: str | None = None
        self.tariff_code: str | None = None

    def _gql(self, query: str, variables: dict, auth: bool = True) -> dict:
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = self._auth()
        r = api.request(self._client, "POST", GRAPHQL, json={"query": query, "variables": variables}, headers=headers)
        r.raise_for_status()
        body = r.json()
        if body.get("errors"):
            raise OctopusError(body["errors"][0].get("message", "GraphQL error"))
        return body["data"]

    def _auth(self) -> str:
        # Kraken tokens last 60 minutes; refresh a little early.
        if not self._token or time.monotonic() - self._token_at > 50 * 60:
            data = self._gql(TOKEN_Q, {"k": self._key}, auth=False)
            self._token = data["obtainKrakenToken"]["token"]
            self._token_at = time.monotonic()
        return self._token

    def discover(self) -> None:
        data = self._gql(ACCOUNT_Q, {"a": self._account})
        for agreement in data["account"]["electricityAgreements"]:
            code = (agreement.get("tariff") or {}).get("tariffCode")
            for meter in agreement["meterPoint"]["meters"]:
                for device in meter["smartDevices"]:
                    self.device_id = self.device_id or device["deviceId"]
                    self.tariff_code = self.tariff_code or code
        if not self.device_id:
            raise OctopusError("No smart meter device found. A Home Mini is needed for 10-second data.")
        log.info("Using smart device ending %s, tariff %s", self.device_id[-4:], self.tariff_code)

    def telemetry(self, start: datetime, end: datetime) -> list[Sample]:
        if not self.device_id:
            self.discover()
        seen: dict[datetime, float] = {}
        t = start
        while t < end:
            e = min(t + CHUNK, end)
            rows = (
                self._gql(
                    TELEMETRY_Q,
                    {"d": self.device_id, "s": t.astimezone(UTC).isoformat(), "e": e.astimezone(UTC).isoformat()},
                )["smartMeterTelemetry"]
                or []
            )
            for row in rows:
                if row.get("demand") is not None:
                    seen[datetime.fromisoformat(row["readAt"])] = float(row["demand"])
            t = e
        return [Sample(at, w) for at, w in sorted(seen.items())]

    def half_hours(self, fuel: str, start: datetime, end: datetime) -> list[HalfHour]:
        """Settled half hours of ``fuel`` between ``start`` and ``end``. The newest are a day or two old."""
        out: list[HalfHour] = []
        cursor = None
        while True:
            data = self._gql(
                MEASUREMENTS_Q % FILTERS[fuel],
                {
                    "a": self._account,
                    "s": start.astimezone(UTC).isoformat(),
                    "e": end.astimezone(UTC).isoformat(),
                    "c": cursor,
                },
            )
            pages = [p["measurements"] for p in data["account"]["properties"] if p.get("measurements")]
            out += [_half_hour(e["node"]) for page in pages for e in page["edges"]]
            # With several properties only the first can be followed past a page; 1000 rows is 20 days.
            more = pages[0]["pageInfo"] if pages else {}
            if not more.get("hasNextPage") or len(pages) > 1:
                return out
            cursor = more["endCursor"]

    @property
    def http(self) -> httpx.Client:
        return self._client
