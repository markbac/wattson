"""Octopus Energy client: Kraken token, smart device lookup and 10-second telemetry."""

from __future__ import annotations

import logging
import time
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

CHUNK = timedelta(hours=2)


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

    @property
    def http(self) -> httpx.Client:
        return self._client
