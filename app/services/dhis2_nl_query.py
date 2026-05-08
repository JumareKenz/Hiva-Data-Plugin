"""
DHIS2 Natural Language Query Service - Enhanced Version.

Translates natural language questions into DHIS2 analytics API parameters,
executes the query, and narrates results.

Enhanced to handle:
- Vague questions ("show everything")
- Program identification (TB, Malaria, Immunization, etc.)
- Multiple indicators in one query
- Questions about available data ("what do we have")
- Better fallback behavior when no exact match
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from app.services.dhis2_analytics import get_dhis2_analytics
from app.services.dhis2_metadata_cache import get_dhis2_metadata_cache

logger = logging.getLogger("hiva.dhis2_nl_query")

# Period patterns
PERIOD_PATTERNS = {
    "last month": "LAST_MONTH",
    "this month": "THIS_MONTH",
    "last 3 months": "LAST_3_MONTHS",
    "last 6 months": "LAST_6_MONTHS",
    "last 12 months": "LAST_12_MONTHS",
    "last year": "LAST_YEAR",
    "this year": "THIS_YEAR",
    "last quarter": "LAST_QUARTER",
    "this quarter": "THIS_QUARTER",
    "last 4 quarters": "LAST_4_QUARTERS",
    "this financial year": "THIS_FINANCIAL_YEAR",
    "last financial year": "LAST_FINANCIAL_YEAR",
    "q1": "2024Q1",
    "q2": "2024Q2",
    "q3": "2024Q3",
    "q4": "2024Q4",
}

# Program keywords mapping to common indicator patterns
PROGRAM_KEYWORDS = {
    "tb": ["tb", "tuberculosis", "rifampicin", " MDR", "XDR"],
    "malaria": ["malaria", "fever", "confirm", "rdt", "act"],
    "immunization": ["immun", "vaccine", "measles", "bcg", "polio", "pentavalent", "dtp", " Rota", "pcv", "ipv"],
    "mnch": ["anc", "delivery", "pncd", "maternal", "newborn", "child", "under5", "under five"],
    "nutrition": ["nutrition", "gam", "sam", "muac", "wasting", "stunting"],
    "hiv": ["hiv", "aids", "art", "hts", "pmtct", "tx_", "prep", "pep"],
    "covid": ["covid", "corona", "vaccin", "pcr", "antigen"],
    "screening": ["screen", "cervical", "cancer", "hypertension", "diabetes"],
    "wash": ["water", "sanitation", "hygiene", "latrine"],
}

# Common indicator suffixes/patterns
INDICATOR_PATTERNS = [
    "cases", "deaths", "positive", "negative", "total",
    "coverage", "rate", "percentage", "proportion",
    "new", "current", "active", "treated", "tested",
    "suspect", "confirmed", "probable", "death",
]


class Dhis2NaturalLanguageQuery:
    """Enhanced service for natural language queries against DHIS2."""

    def __init__(self):
        self._analytics = get_dhis2_analytics()
        self._cache = get_dhis2_metadata_cache()

    async def query(
        self,
        connection_id: str,
        org_id: str,
        question: str,
    ) -> Dict[str, Any]:
        """Process a natural language question and return results."""
        
        # Step 1: Parse question comprehensively
        parsed = self._parse_question(question)
        logger.info(f"Parsed question: {parsed}")

        # Step 2: Handle special cases
        if parsed.get("is_list_request"):
            return await self._handle_list_request(connection_id, parsed)

        if parsed.get("is_vague"):
            return await self._handle_vague_question(connection_id, org_id, parsed)

        # Step 3: Search for matching indicators/data elements
        matches = await self._search_metadata(
            connection_id,
            parsed.get("search_terms", []),
            parsed.get("program_filter"),
            limit=15,
        )

        if not matches:
            # Fallback: get recent/default indicators
            matches = await self._get_default_indicators(connection_id)

        if not matches:
            return {
                "success": False,
                "error": "No data available in DHIS2. Please refresh the metadata cache first.",
                "parsed": parsed,
            }

        # Step 4: Build query with multiple indicators if mentioned
        dx_codes = []
        for match in matches[:5]:  # Up to 5 indicators
            if match.get("code"):
                dx_codes.append(match["code"])

        if not dx_codes:
            return {
                "success": False,
                "error": "Could not resolve indicators to codes. Try using the dropdown selectors.",
                "parsed": parsed,
            }

        # Step 5: Determine periods
        pe_codes = parsed.get("periods", ["LAST_4_QUARTERS"])  # Default to 4 quarters for trends
        if parsed.get("is_trend"):
            pe_codes = ["LAST_4_QUARTERS"]

        # Step 6: Execute query
        result = await self._analytics.query_analytics(
            connection_id=connection_id,
            org_id=org_id,
            dx=dx_codes,
            pe=pe_codes,
            ou=["USER_ORGUNIT"],  # Default
            skip_meta=False,
            output_id_scheme="CODE",
        )

        if not result.get("success"):
            return {
                "success": False,
                "error": result.get("error", "Query failed"),
                "parsed": parsed,
            }

        # Step 7: Generate narration
        narration = await self._narrate_results(
            question=question,
            parsed=parsed,
            query_result=result,
            matches=matches,
        )

        return {
            "success": True,
            "question": question,
            "parsed": parsed,
            "dx_codes": dx_codes,
            "indicator_names": [m.get("display_name", m.get("code", "")) for m in matches[:5]],
            "pe_codes": pe_codes,
            "headers": result.get("headers", []),
            "rows": result.get("rows", []),
            "metadata": result.get("metadata", {}),
            "narration": narration,
            "row_count": result.get("height", 0),
            "suggestions": self._generate_suggestions(matches),
        }

    def _parse_question(self, question: str) -> Dict[str, Any]:
        """Comprehensive question parsing."""
        question_lower = question.lower()

        # Check for special question types
        is_list_request = any(
            pattern in question_lower 
            for pattern in ["what do we have", "what data", "list all", "show all", "available"]
        )
        
        is_vague = any(
            pattern in question_lower
            for pattern in ["everything", "all data", "general", "overview", "summary"]
        )

        # Extract periods
        periods = []
        for pattern, period_code in PERIOD_PATTERNS.items():
            if pattern in question_lower:
                periods.append(period_code)

        # Detect if asking for trend
        is_trend = any(
            pattern in question_lower
            for pattern in ["trend", "over time", "historical", "change", "comparison"]
        )

        # Detect if asking for comparison
        is_comparison = any(
            pattern in question_lower
            for pattern in ["compare", "vs", "versus", "difference", "instead of"]
        )

        # Extract program filter
        program_filter = None
        for program, keywords in PROGRAM_KEYWORDS.items():
            if any(kw in question_lower for kw in keywords):
                program_filter = program
                break

        # Extract search terms (all relevant words)
        stop_words = {
            "show", "what", "how", "many", "total", "give", "me", "the", "a", "an",
            "is", "are", "was", "were", "in", "for", "of", "to", "with", "by",
            "and", "or", "but", "at", "from", "this", "that", "these", "those",
            "please", "could", "would", "should", "can", "may", "might",
            "last", "this", "next", "all", "every",
        }
        
        words = question_lower.split()
        search_terms = [w for w in words if w not in stop_words and len(w) > 2]
        
        # Add program terms to search
        if program_filter:
            search_terms.extend(PROGRAM_KEYWORDS[program_filter])

        return {
            "periods": periods,
            "search_terms": search_terms,
            "program_filter": program_filter,
            "is_trend": is_trend,
            "is_comparison": is_comparison,
            "is_list_request": is_list_request,
            "is_vague": is_vague,
        }

    async def _search_metadata(
        self,
        connection_id: str,
        search_terms: List[str],
        program_filter: Optional[str],
        limit: int = 15,
    ) -> List[Dict[str, Any]]:
        """Search metadata for matching indicators/data elements."""
        
        all_matches = []
        seen_ids = set()

        # Search for each term
        for term in search_terms[:5]:  # Limit searches
            if len(term) < 2:
                continue
                
            # Search indicators
            indicators = await self._cache.get_indicators(connection_id, term, limit=10)
            for ind in indicators:
                if ind["uid"] not in seen_ids:
                    ind["match_type"] = "indicator"
                    ind["match_term"] = term
                    all_matches.append(ind)
                    seen_ids.add(ind["uid"])

            # Search data elements
            data_elements = await self._cache.get_data_elements(connection_id, term, limit=10)
            for de in data_elements:
                if de["uid"] not in seen_ids:
                    de["match_type"] = "data_element"
                    de["match_term"] = term
                    all_matches.append(de)
                    seen_ids.add(de["uid"])

        # If we have a program filter, prioritize matching indicators
        if program_filter:
            # Reorder to prioritize program matches
            def sort_key(item):
                is_program = item.get("match_term", "").lower() in PROGRAM_KEYWORDS.get(program_filter, [])
                return (not is_program, item.get("display_name", ""))
            
            all_matches.sort(key=sort_key)

        return all_matches[:limit]

    async def _get_default_indicators(
        self, connection_id: str
    ) -> List[Dict[str, Any]]:
        """Get default/recent indicators when no search matches."""
        indicators = await self._cache.get_indicators(connection_id, limit=10)
        if indicators:
            return indicators
        
        data_elements = await self._cache.get_data_elements(connection_id, limit=10)
        return data_elements

    async def _handle_list_request(
        self, connection_id: str, parsed: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Handle 'what data do we have' type questions."""
        
        indicators = await self._cache.get_indicators(connection_id, limit=50)
        data_elements = await self._cache.get_data_elements(connection_id, limit=30)
        org_units = await self._cache.get_org_units(connection_id, limit=20)

        # Group by program type based on names
        by_program = {"HIV": [], "TB": [], "Malaria": [], "Immunization": [], "MNCH": [], "Other": []}
        
        for ind in indicators:
            name = ind.get("display_name", "").lower()
            assigned = False
            for prog, keywords in PROGRAM_KEYWORDS.items():
                if any(kw in name for kw in keywords):
                    by_program[prog].append(ind)
                    assigned = True
                    break
            if not assigned:
                by_program["Other"].append(ind)

        summary = []
        for prog, items in by_program.items():
            if items:
                summary.append({
                    "program": prog,
                    "count": len(items),
                    "examples": [f"{i.get('display_name', i.get('code'))}" for i in items[:3]]
                })

        narration = f"Found {len(indicators)} indicators and {len(data_elements)} data elements in your DHIS2. "
        narration += f"Covering {len(org_units)} organisation units. "

        if summary:
            narration += "Available programs: " + ", ".join([s["program"] for s in summary if s["count"] > 0])

        return {
            "success": True,
            "question_type": "list_available",
            "indicators_count": len(indicators),
            "data_elements_count": len(data_elements),
            "org_units_count": len(org_units),
            "programs": summary,
            "narration": narration,
            "row_count": 0,
            "suggestions": [
                "Try specifying a program: 'Show TB data'",
                "Try specifying a period: 'for last quarter'",
                "Use dropdowns for precise selection",
            ],
        }

    async def _handle_vague_question(
        self, connection_id: str, org_id: str, parsed: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Handle vague questions like 'show everything'."""

        # Get default recent indicators
        indicators = await self._cache.get_indicators(connection_id, limit=10)

        if not indicators:
            return {
                "success": False,
                "error": "No data available. Please refresh the metadata cache.",
                "parsed": parsed,
            }

        # Query first few indicators for last 4 quarters
        dx_codes = [ind.get("code") for ind in indicators[:5] if ind.get("code")]

        result = await self._analytics.query_analytics(
            connection_id=connection_id,
            org_id=org_id,
            dx=dx_codes,
            pe=["LAST_4_QUARTERS"],
            ou=["USER_ORGUNIT"],
            skip_meta=False,
            output_id_scheme="CODE",
        )

        if not result.get("success"):
            return {
                "success": False,
                "error": result.get("error", "Query failed"),
                "parsed": parsed,
            }

        narration = f"Showing overview of {len(dx_codes)} key indicators over the last 4 quarters. "
        narration += f"Found {result.get('height', 0)} data points. "
        narration += "Use the dropdowns to drill down into specific programs or indicators."

        return {
            "success": True,
            "question_type": "overview",
            "dx_codes": dx_codes,
            "indicator_names": [ind.get("display_name", ind.get("code")) for ind in indicators[:5]],
            "pe_codes": ["LAST_4_QUARTERS"],
            "headers": result.get("headers", []),
            "rows": result.get("rows", []),
            "narration": narration,
            "row_count": result.get("height", 0),
            "suggestions": [
                "Specify a program: 'Show TB data'",
                "Specify a period: 'for last month'",
                "Specify a location: 'in Lusaka'",
            ],
        }

    def _generate_suggestions(self, matches: List[Dict]) -> List[str]:
        """Generate follow-up suggestions based on what was found."""
        suggestions = []

        if len(matches) > 5:
            suggestions.append(f"Found {len(matches)} matches. Try being more specific.")

        # Check for program variety
        programs_found = set()
        for m in matches[:5]:
            name = m.get("display_name", "").lower()
            for prog, keywords in PROGRAM_KEYWORDS.items():
                if any(kw in name for kw in keywords):
                    programs_found.add(prog)
                    break

        if len(programs_found) > 1:
            suggestions.append(f"Found data for: {', '.join(programs_found)}. Try focusing on one program.")

        suggestions.extend([
            "Add a time period: 'for last quarter'",
            "Specify a location: 'in Lusaka'",
            "Use dropdowns for precise selection",
        ])

        return suggestions[:3]

    async def _narrate_results(
        self,
        question: str,
        parsed: Dict[str, Any],
        query_result: Dict[str, Any],
        matches: List[Dict],
    ) -> str:
        """Generate narration with context awareness."""
        rows = query_result.get("rows", [])
        height = query_result.get("height", 0)
        metadata = query_result.get("metadata", {})

        if height == 0:
            return "No data found. Try selecting different indicators, periods, or locations using the dropdowns."

        # Extract values for summary
        values = []
        for row in rows:
            if len(row) >= 4:
                try:
                    values.append(float(row[3]))
                except (ValueError, IndexError):
                    pass

        # Build context-aware narrative
        parts = []

        # What was queried
        indicator_names = [m.get("display_name", m.get("code")) for m in matches[:3]]
        if len(indicator_names) == 1:
            parts.append(f"Queried: {indicator_names[0]}")
        elif len(indicator_names) > 1:
            parts.append(f"Queried {len(indicator_names)} indicators: {', '.join(indicator_names[:2])}...")

        # Data summary
        if values:
            total = sum(values)
            avg = total / len(values)
            max_val = max(values)
            min_val = min(values)

            if height == 1:
                parts.append(f"Total: {int(total):,}")
            else:
                parts.append(f"{height} data points. Total: {int(total):,}, Avg: {int(avg):,}, Range: {int(min_val):,} - {int(max_val):,}")

        # Period context
        if parsed.get("periods"):
            parts.append(f"Period: {', '.join(parsed['periods'])}")
        elif parsed.get("is_trend"):
            parts.append("Showing 4-quarter trend")

        # Program context
        if parsed.get("program_filter"):
            parts.append(f"Program: {parsed['program_filter'].upper()}")

        narration = ". ".join(parts) + "."

        # Add trend analysis if applicable
        if parsed.get("is_trend") and len(values) >= 2:
            trend = self._calculate_trend(values)
            if trend:
                narration += f" Trend: {trend}."

        return narration

    def _calculate_trend(self, values: List[float]) -> Optional[str]:
        """Calculate trend from values."""
        if len(values) < 2:
            return None

        # Simple: compare first half to second half
        mid = len(values) // 2
        first_half = values[:mid]
        second_half = values[mid:]

        if not first_half or not second_half:
            return None

        avg_first = sum(first_half) / len(first_half)
        avg_second = sum(second_half) / len(second_half)

        if avg_second == 0:
            return None

        change = ((avg_second - avg_first) / avg_first) * 100

        if change > 20:
            return f"+{int(change)}% (increasing)"
        elif change > 5:
            return f"+{int(change)}% (slightly increasing)"
        elif change < -20:
            return f"{int(change)}% (decreasing)"
        elif change < -5:
            return f"{int(change)}% (slightly decreasing)"
        else:
            return "stable (no significant change)"


# Singleton
_nl_query_service: Optional[Dhis2NaturalLanguageQuery] = None


def get_dhis2_nl_query() -> Dhis2NaturalLanguageQuery:
    global _nl_query_service
    if _nl_query_service is None:
        _nl_query_service = Dhis2NaturalLanguageQuery()
    return _nl_query_service