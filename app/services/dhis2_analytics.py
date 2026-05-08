"""
DHIS2 Analytics Query Service.

Executes analytics queries against DHIS2 instances and returns aggregated data.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

from app.core.credential_crypto import get_crypto, _zero_bytes
from app.core.platform_db import get_platform_db

logger = logging.getLogger("hiva.dhis2_analytics")

DEFAULT_TIMEOUT = 120  # seconds


class Dhis2AnalyticsQuery:
    """Service for executing analytics queries against DHIS2."""

    def __init__(self):
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        return self._client

    async def close(self):
        if self._client:
            await self._client.aclose()
            self._client = None

    async def get_connection_credentials(
        self, connection_id: str, org_id: str
    ) -> Optional[tuple]:
        """Get decrypted URL, username, password for a connection."""
        pool = get_platform_db()
        async with pool.acquire() as db:
            row = await db.fetchrow(
                """
                SELECT dhis2_url, username_encrypted, password_encrypted, encryption_key_id
                FROM dhis2_connections 
                WHERE id = $1 AND org_id = $2 AND status = 'active'
                """,
                connection_id, org_id,
            )

        if not row:
            return None

        crypto = get_crypto()
        dek = crypto.unwrap_dek(row["encryption_key_id"], org_id)
        try:
            username = crypto.decrypt_field(row["username_encrypted"], dek)
            password = crypto.decrypt_field(row["password_encrypted"], dek)
        finally:
            _zero_bytes(dek)

        return row["dhis2_url"], username, password

    async def query_analytics(
        self,
        connection_id: str,
        org_id: str,
        dx: List[str],  # data element/indicator UIDs or codes
        pe: List[str],  # periods (e.g., "2024Q1", "LAST_12_MONTHS")
        ou: List[str],  # org unit UIDs or "USER_ORGUNIT", "LEVEL-3"
        filters: Optional[List[str]] = None,
        skip_meta: bool = True,
        output_id_scheme: str = "UID",
    ) -> Dict[str, Any]:
        """
        Execute an analytics query against DHIS2.
        
        Args:
            connection_id: The DHIS2 connection ID
            org_id: The organisation ID
            dx: List of data element/indicator IDs or codes
            pe: List of period identifiers
            ou: List of org unit identifiers
            filters: Optional filter dimensions
            skip_meta: Skip metadata in response (faster)
            output_id_scheme: Use UID, CODE, or NAME
        
        Returns:
            Dict with success, data, metadata, error
        """
        creds = await self.get_connection_credentials(connection_id, org_id)
        if not creds:
            return {"success": False, "error": "Connection not found or not active"}

        dhis2_url, username, password = creds
        client = await self._get_client()
        base_url = dhis2_url.rstrip("/")

        # Build query parameters.
        # DHIS2 analytics accepts repeated `dimension` and `filter` keys.
        # httpx encodes a list value as multiple query parameters with the
        # same name, which is the correct wire format.
        dimensions: List[str] = []
        if dx:
            dimensions.append("dx:" + ";".join(dx))
        if pe:
            dimensions.append("pe:" + ";".join(pe))
        if ou:
            dimensions.append("ou:" + ";".join(ou))

        filter_list: List[str] = []
        if filters:
            for f in filters:
                filter_list.append(f)

        params: Dict[str, Any] = {"dimension": dimensions}
        if filter_list:
            params["filter"] = filter_list
        if skip_meta:
            params["skipMeta"] = "true"
        params["outputIdScheme"] = output_id_scheme

        # Make request
        url = f"{base_url}/api/analytics.json"

        try:
            resp = await client.get(
                url,
                params=params,
                auth=(username, password),
            )

            if resp.status_code == 401:
                return {"success": False, "error": "Authentication failed - check credentials"}
            if resp.status_code == 403:
                return {"success": False, "error": "Access denied - insufficient permissions"}
            if resp.status_code == 409:
                # Validation error
                error_data = resp.json()
                return {"success": False, "error": error_data.get("message", "Query validation failed")}
            if resp.status_code == 500:
                return {"success": False, "error": "DHIS2 server error"}

            resp.raise_for_status()
            data = resp.json()

            return {
                "success": True,
                "headers": data.get("headers", []),
                "rows": data.get("rows", []),
                "height": data.get("height", 0),
                "width": data.get("width", 0),
                "metadata": data.get("metaData", {}) if not skip_meta else {},
            }

        except httpx.TimeoutException:
            return {"success": False, "error": "Request timed out - try a smaller date range"}
        except httpx.HTTPStatusError as e:
            return {"success": False, "error": f"HTTP error: {e.response.status_code}"}
        except Exception as e:
            logger.error(f"Analytics query failed: {e}")
            return {"success": False, "error": str(e)}

    async def query_indicator_by_code(
        self,
        connection_id: str,
        org_id: str,
        indicator_codes: List[str],
        periods: List[str],
        org_units: List[str],
    ) -> Dict[str, Any]:
        """
        Query indicators by their CODE (more stable than UID).
        
        This uses CODE as input scheme so we can pass indicator codes directly.
        """
        creds = await self.get_connection_credentials(connection_id, org_id)
        if not creds:
            return {"success": False, "error": "Connection not found or not active"}

        dhis2_url, username, password = creds
        client = await self._get_client()
        base_url = dhis2_url.rstrip("/")

        # Build query using CODE as input scheme
        dx_str = ";".join(indicator_codes)
        pe_str = ";".join(periods)
        ou_str = ";".join(org_units)

        url = f"{base_url}/api/analytics.json"

        try:
            resp = await client.get(
                url,
                params={
                    "dimension": [f"dx:{dx_str}", f"pe:{pe_str}", f"ou:{ou_str}"],
                    "inputIdScheme": "CODE",
                    "outputIdScheme": "CODE",
                    "skipMeta": "true",
                },
                auth=(username, password),
            )
            resp.raise_for_status()
            data = resp.json()

            return {
                "success": True,
                "rows": data.get("rows", []),
                "metadata": data.get("metaData", {}),
            }

        except Exception as e:
            logger.error(f"Query by code failed: {e}")
            return {"success": False, "error": str(e)}


# Singleton instance
_analytics_service: Optional[Dhis2AnalyticsQuery] = None


def get_dhis2_analytics() -> Dhis2AnalyticsQuery:
    global _analytics_service
    if _analytics_service is None:
        _analytics_service = Dhis2AnalyticsQuery()
    return _analytics_service