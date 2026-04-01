"""
Morning Briefing MCP Server
============================
A smart morning briefing generator that combines calendar events, weather data,
and task priorities into a structured daily briefing.

Built by LIMITLESS Automation | https://limitless-automation.com
"""

import json
import os
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
from enum import Enum

import httpx
from pydantic import BaseModel, Field, ConfigDict, field_validator
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

OPENWEATHER_API_KEY = os.environ.get("OPENWEATHER_API_KEY", "")
GOOGLE_CALENDAR_API_KEY = os.environ.get("GOOGLE_CALENDAR_API_KEY", "")
GOOGLE_CALENDAR_ID = os.environ.get("GOOGLE_CALENDAR_ID", "primary")
DEFAULT_CITY = os.environ.get("BRIEFING_DEFAULT_CITY", "Vienna")
DEFAULT_UNITS = os.environ.get("BRIEFING_UNITS", "metric")  # metric / imperial
DEFAULT_LANG = os.environ.get("BRIEFING_LANG", "en")  # en, de, fr, es, ...

OPENWEATHER_BASE = "https://api.openweathermap.org/data/2.5"
GOOGLE_CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"

HTTP_TIMEOUT = 15.0

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("morning_briefing_mcp")

# ---------------------------------------------------------------------------
# FastMCP Server
# ---------------------------------------------------------------------------

mcp = FastMCP("morning_briefing_mcp")

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

async def _http_get(url: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """Shared HTTP GET helper with error handling."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        resp = await client.get(url, params=params)
        resp.raise_for_status()
        return resp.json()


def _format_temp(temp: float, units: str) -> str:
    """Format temperature with correct unit symbol."""
    symbol = "°C" if units == "metric" else "°F"
    return f"{temp:.0f}{symbol}"


def _weather_emoji(icon_code: str) -> str:
    """Map OpenWeatherMap icon codes to emoji."""
    mapping = {
        "01d": "☀️", "01n": "🌙",
        "02d": "⛅", "02n": "☁️",
        "03d": "☁️", "03n": "☁️",
        "04d": "☁️", "04n": "☁️",
        "09d": "🌧️", "09n": "🌧️",
        "10d": "🌦️", "10n": "🌧️",
        "11d": "⛈️", "11n": "⛈️",
        "13d": "❄️", "13n": "❄️",
        "50d": "🌫️", "50n": "🌫️",
    }
    return mapping.get(icon_code, "🌡️")


def _format_time(iso_string: str, tz_offset: int = 0) -> str:
    """Format ISO datetime to human-readable time (HH:MM)."""
    try:
        dt = datetime.fromisoformat(iso_string.replace("Z", "+00:00"))
        return dt.strftime("%H:%M")
    except (ValueError, AttributeError):
        return iso_string


def _priority_score(event: Dict[str, Any]) -> int:
    """Score calendar events for priority sorting (lower = higher priority)."""
    score = 50
    summary = (event.get("summary") or "").lower()
    
    # All-day events are lower priority
    if "date" in event.get("start", {}):
        score += 20
    
    # Keywords that increase priority
    high_priority = ["meeting", "call", "deadline", "review", "standup", "interview",
                     "termin", "besprechung", "frist", "wichtig", "urgent"]
    if any(kw in summary for kw in high_priority):
        score -= 30
    
    # Keywords that decrease priority
    low_priority = ["lunch", "break", "optional", "fyi", "pause", "mittagessen"]
    if any(kw in summary for kw in low_priority):
        score += 15
    
    return score


# ---------------------------------------------------------------------------
# Input Models
# ---------------------------------------------------------------------------

class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON = "json"


class BriefingGenerateInput(BaseModel):
    """Input for generating a complete morning briefing."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    
    city: str = Field(
        default="",
        description="City for weather data (e.g., 'Vienna', 'Berlin', 'New York'). "
                    "Leave empty to use the default city from environment.",
        max_length=100,
    )
    units: Optional[str] = Field(
        default=None,
        description="Temperature units: 'metric' (°C) or 'imperial' (°F). Default: metric.",
    )
    lang: Optional[str] = Field(
        default=None,
        description="Language for weather descriptions (e.g., 'en', 'de', 'fr'). Default: en.",
    )
    include_weather: bool = Field(default=True, description="Include weather section in briefing.")
    include_calendar: bool = Field(default=True, description="Include calendar events in briefing.")
    include_priorities: bool = Field(default=True, description="Include smart priorities section.")
    include_week_preview: bool = Field(default=False, description="Include 7-day weather forecast.")
    response_format: ResponseFormat = Field(
        default=ResponseFormat.MARKDOWN,
        description="Output format: 'markdown' for human-readable or 'json' for structured data.",
    )
    
    @field_validator("units")
    @classmethod
    def validate_units(cls, v: Optional[str]) -> Optional[str]:
        if v and v not in ("metric", "imperial"):
            raise ValueError("units must be 'metric' or 'imperial'")
        return v


class WeatherInput(BaseModel):
    """Input for standalone weather check."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    
    city: str = Field(
        default="",
        description="City name (e.g., 'Vienna', 'Berlin'). Leave empty for default.",
        max_length=100,
    )
    units: Optional[str] = Field(default=None, description="'metric' or 'imperial'.")
    lang: Optional[str] = Field(default=None, description="Language code (e.g., 'de', 'en').")
    include_forecast: bool = Field(default=False, description="Include 5-day / 3-hour forecast.")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class CalendarInput(BaseModel):
    """Input for calendar events retrieval."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    
    days_ahead: int = Field(
        default=1,
        description="Number of days to look ahead (1 = today only, 7 = full week).",
        ge=1, le=14,
    )
    max_events: int = Field(default=20, description="Maximum events to return.", ge=1, le=50)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class PriorityInput(BaseModel):
    """Input for smart priority extraction from calendar."""
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    
    max_priorities: int = Field(default=5, description="Maximum priorities to extract.", ge=1, le=10)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


# ---------------------------------------------------------------------------
# Data fetchers
# ---------------------------------------------------------------------------

async def _fetch_weather(city: str, units: str, lang: str) -> Dict[str, Any]:
    """Fetch current weather from OpenWeatherMap."""
    if not OPENWEATHER_API_KEY:
        return {"error": "OPENWEATHER_API_KEY not set. Get a free key at https://openweathermap.org/api"}
    
    data = await _http_get(f"{OPENWEATHER_BASE}/weather", {
        "q": city,
        "appid": OPENWEATHER_API_KEY,
        "units": units,
        "lang": lang,
    })
    return data


async def _fetch_forecast(city: str, units: str, lang: str) -> Dict[str, Any]:
    """Fetch 5-day forecast from OpenWeatherMap."""
    if not OPENWEATHER_API_KEY:
        return {"error": "OPENWEATHER_API_KEY not set."}
    
    data = await _http_get(f"{OPENWEATHER_BASE}/forecast", {
        "q": city,
        "appid": OPENWEATHER_API_KEY,
        "units": units,
        "lang": lang,
    })
    return data


async def _fetch_calendar_events(days_ahead: int, max_events: int) -> List[Dict[str, Any]]:
    """Fetch calendar events from Google Calendar API."""
    if not GOOGLE_CALENDAR_API_KEY:
        return [{"error": "GOOGLE_CALENDAR_API_KEY not set. Set up at https://console.cloud.google.com"}]
    
    now = datetime.now(timezone.utc)
    time_min = now.isoformat()
    time_max = (now + timedelta(days=days_ahead)).replace(
        hour=23, minute=59, second=59
    ).isoformat()
    
    data = await _http_get(
        f"{GOOGLE_CALENDAR_BASE}/calendars/{GOOGLE_CALENDAR_ID}/events",
        {
            "key": GOOGLE_CALENDAR_API_KEY,
            "timeMin": time_min,
            "timeMax": time_max,
            "maxResults": max_events,
            "singleEvents": "true",
            "orderBy": "startTime",
        },
    )
    return data.get("items", [])


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

def _format_weather_md(data: Dict[str, Any], units: str) -> str:
    """Format weather data as Markdown."""
    if "error" in data:
        return f"⚠️ Weather: {data['error']}"
    
    main = data.get("main", {})
    weather = data.get("weather", [{}])[0]
    wind = data.get("wind", {})
    icon = weather.get("icon", "")
    
    lines = [
        f"### {_weather_emoji(icon)} Weather — {data.get('name', 'Unknown')}",
        "",
        f"**{weather.get('description', '').title()}**",
        f"🌡️ {_format_temp(main.get('temp', 0), units)} "
        f"(feels like {_format_temp(main.get('feels_like', 0), units)})",
        f"⬇️ {_format_temp(main.get('temp_min', 0), units)} / "
        f"⬆️ {_format_temp(main.get('temp_max', 0), units)}",
        f"💧 Humidity: {main.get('humidity', 0)}%",
        f"💨 Wind: {wind.get('speed', 0)} {'m/s' if units == 'metric' else 'mph'}",
    ]
    
    if data.get("rain"):
        lines.append(f"🌧️ Rain (1h): {data['rain'].get('1h', 0)} mm")
    if data.get("snow"):
        lines.append(f"❄️ Snow (1h): {data['snow'].get('1h', 0)} mm")
    
    return "\n".join(lines)


def _format_calendar_md(events: List[Dict[str, Any]], title: str = "Today's Schedule") -> str:
    """Format calendar events as Markdown."""
    if not events:
        return f"### 📅 {title}\n\nNo events scheduled. Time for deep work! 🎯"
    
    if isinstance(events[0], dict) and "error" in events[0]:
        return f"⚠️ Calendar: {events[0]['error']}"
    
    lines = [f"### 📅 {title}", ""]
    
    for event in events:
        start = event.get("start", {})
        summary = event.get("summary", "No title")
        location = event.get("location", "")
        
        if "dateTime" in start:
            time_str = _format_time(start["dateTime"])
            end_time = _format_time(event.get("end", {}).get("dateTime", ""))
            time_display = f"🕐 {time_str}–{end_time}"
        else:
            time_display = "📌 All day"
        
        line = f"- {time_display} — **{summary}**"
        if location:
            line += f" 📍 {location}"
        lines.append(line)
    
    return "\n".join(lines)


def _format_priorities_md(events: List[Dict[str, Any]], max_items: int) -> str:
    """Extract and format smart priorities from calendar events."""
    if not events or (isinstance(events[0], dict) and "error" in events[0]):
        return "### 🎯 Priorities\n\nNo calendar data available for priority extraction."
    
    # Filter out all-day and low-priority events, sort by priority score
    scored = [(e, _priority_score(e)) for e in events]
    scored.sort(key=lambda x: x[1])
    
    top = scored[:max_items]
    
    lines = ["### 🎯 Today's Priorities", ""]
    for i, (event, score) in enumerate(top, 1):
        summary = event.get("summary", "Untitled")
        start = event.get("start", {})
        
        if "dateTime" in start:
            time_str = _format_time(start["dateTime"])
            lines.append(f"{i}. **{summary}** at {time_str}")
        else:
            lines.append(f"{i}. **{summary}** (all day)")
    
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool(
    name="briefing_generate",
    annotations={
        "title": "Generate Morning Briefing",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def briefing_generate(params: BriefingGenerateInput) -> str:
    """Generate a complete, structured morning briefing combining weather, calendar events, and smart priorities.

    This is the main tool — it produces a ready-to-read daily briefing that helps you
    start your day with full context. Sections can be toggled on/off individually.

    Args:
        params (BriefingGenerateInput): Configuration for the briefing including:
            - city (str): City for weather data
            - units (str): Temperature units (metric/imperial)
            - lang (str): Language for weather descriptions
            - include_weather (bool): Include weather section
            - include_calendar (bool): Include calendar events
            - include_priorities (bool): Include smart priorities
            - include_week_preview (bool): Include 7-day forecast
            - response_format (str): 'markdown' or 'json'

    Returns:
        str: Complete morning briefing in the requested format
    """
    city = params.city or DEFAULT_CITY
    units = params.units or DEFAULT_UNITS
    lang = params.lang or DEFAULT_LANG
    now = datetime.now()
    
    briefing_data: Dict[str, Any] = {
        "generated_at": now.isoformat(),
        "date": now.strftime("%A, %B %d, %Y"),
    }
    
    sections_md: List[str] = [
        f"# ☀️ Morning Briefing",
        f"**{now.strftime('%A, %B %d, %Y')}** — Generated at {now.strftime('%H:%M')}",
        "",
        "---",
    ]
    
    # Weather
    if params.include_weather:
        try:
            weather_data = await _fetch_weather(city, units, lang)
            briefing_data["weather"] = weather_data
            sections_md.append(_format_weather_md(weather_data, units))
            sections_md.append("")
        except Exception as e:
            err_msg = f"⚠️ Weather unavailable: {type(e).__name__}"
            sections_md.append(err_msg)
            briefing_data["weather"] = {"error": str(e)}
    
    # Calendar
    events: List[Dict[str, Any]] = []
    if params.include_calendar or params.include_priorities:
        try:
            events = await _fetch_calendar_events(days_ahead=1, max_events=20)
            briefing_data["events"] = events
        except Exception as e:
            events = [{"error": str(e)}]
            briefing_data["events"] = events
    
    if params.include_calendar:
        sections_md.append(_format_calendar_md(events))
        sections_md.append("")
    
    # Priorities
    if params.include_priorities:
        sections_md.append(_format_priorities_md(events, max_items=5))
        sections_md.append("")
    
    # Week preview
    if params.include_week_preview:
        try:
            forecast_data = await _fetch_forecast(city, units, lang)
            briefing_data["forecast"] = forecast_data
            
            if "list" in forecast_data:
                sections_md.append("### 📊 Week Ahead")
                sections_md.append("")
                # Group by day, show daily summary
                daily: Dict[str, List] = {}
                for entry in forecast_data["list"]:
                    day = entry["dt_txt"][:10]
                    if day not in daily:
                        daily[day] = []
                    daily[day].append(entry)
                
                for day_str, entries in list(daily.items())[:5]:
                    temps = [e["main"]["temp"] for e in entries]
                    desc = entries[len(entries) // 2]["weather"][0]["description"]
                    icon = entries[len(entries) // 2]["weather"][0].get("icon", "")
                    day_date = datetime.strptime(day_str, "%Y-%m-%d")
                    sections_md.append(
                        f"- **{day_date.strftime('%a %d.%m')}**: {_weather_emoji(icon)} {desc.title()}, "
                        f"{_format_temp(min(temps), units)}–{_format_temp(max(temps), units)}"
                    )
                sections_md.append("")
        except Exception as e:
            sections_md.append(f"⚠️ Forecast unavailable: {type(e).__name__}")
            briefing_data["forecast"] = {"error": str(e)}
    
    # Footer
    sections_md.extend([
        "---",
        "*Powered by Morning Briefing MCP — LIMITLESS Automation*",
    ])
    
    if params.response_format == ResponseFormat.JSON:
        return json.dumps(briefing_data, indent=2, default=str)
    
    return "\n".join(sections_md)


@mcp.tool(
    name="briefing_weather",
    annotations={
        "title": "Get Current Weather",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def briefing_weather(params: WeatherInput) -> str:
    """Get current weather conditions and optionally a 5-day forecast for any city.

    Returns temperature, humidity, wind, precipitation, and weather description.
    Supports metric (°C) and imperial (°F) units in multiple languages.

    Args:
        params (WeatherInput): Weather query parameters including:
            - city (str): City name
            - units (str): Temperature units
            - lang (str): Language code
            - include_forecast (bool): Include 5-day forecast
            - response_format (str): Output format

    Returns:
        str: Weather data in the requested format
    """
    city = params.city or DEFAULT_CITY
    units = params.units or DEFAULT_UNITS
    lang = params.lang or DEFAULT_LANG
    
    try:
        weather_data = await _fetch_weather(city, units, lang)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            return f"Error: City '{city}' not found. Please check the spelling."
        return f"Error: Weather API returned status {e.response.status_code}."
    except Exception as e:
        return f"Error: Could not fetch weather — {type(e).__name__}: {e}"
    
    if params.response_format == ResponseFormat.JSON:
        result = {"current": weather_data}
        if params.include_forecast:
            try:
                result["forecast"] = await _fetch_forecast(city, units, lang)
            except Exception:
                result["forecast"] = {"error": "Forecast unavailable"}
        return json.dumps(result, indent=2, default=str)
    
    md = _format_weather_md(weather_data, units)
    
    if params.include_forecast:
        try:
            forecast = await _fetch_forecast(city, units, lang)
            if "list" in forecast:
                md += "\n\n### 📊 5-Day Forecast\n"
                daily: Dict[str, List] = {}
                for entry in forecast["list"]:
                    day = entry["dt_txt"][:10]
                    if day not in daily:
                        daily[day] = []
                    daily[day].append(entry)
                
                for day_str, entries in list(daily.items())[:5]:
                    temps = [e["main"]["temp"] for e in entries]
                    desc = entries[len(entries) // 2]["weather"][0]["description"]
                    icon = entries[len(entries) // 2]["weather"][0].get("icon", "")
                    day_date = datetime.strptime(day_str, "%Y-%m-%d")
                    md += (
                        f"\n- **{day_date.strftime('%a %d.%m')}**: {_weather_emoji(icon)} "
                        f"{desc.title()}, {_format_temp(min(temps), units)}–{_format_temp(max(temps), units)}"
                    )
        except Exception:
            md += "\n\n⚠️ Forecast unavailable."
    
    return md


@mcp.tool(
    name="briefing_calendar_today",
    annotations={
        "title": "Get Calendar Events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def briefing_calendar_today(params: CalendarInput) -> str:
    """Retrieve calendar events for today or upcoming days from Google Calendar.

    Returns events sorted by start time with title, time, location, and status.

    Args:
        params (CalendarInput): Calendar query parameters including:
            - days_ahead (int): Number of days to look ahead (1-14)
            - max_events (int): Maximum events to return (1-50)
            - response_format (str): Output format

    Returns:
        str: Calendar events in the requested format
    """
    try:
        events = await _fetch_calendar_events(params.days_ahead, params.max_events)
    except httpx.HTTPStatusError as e:
        return f"Error: Calendar API returned status {e.response.status_code}. Check your API key."
    except Exception as e:
        return f"Error: Could not fetch calendar — {type(e).__name__}: {e}"
    
    if params.response_format == ResponseFormat.JSON:
        return json.dumps({"events": events, "count": len(events)}, indent=2, default=str)
    
    title = "Today's Schedule" if params.days_ahead == 1 else f"Next {params.days_ahead} Days"
    return _format_calendar_md(events, title=title)


@mcp.tool(
    name="briefing_priorities",
    annotations={
        "title": "Extract Smart Priorities",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def briefing_priorities(params: PriorityInput) -> str:
    """Intelligently extract and rank today's priorities from calendar events.

    Uses keyword analysis to determine which events are most important:
    meetings, deadlines, and reviews rank highest; optional events and
    breaks rank lowest.

    Args:
        params (PriorityInput): Priority extraction parameters including:
            - max_priorities (int): Maximum priorities to extract (1-10)
            - response_format (str): Output format

    Returns:
        str: Prioritized list of today's most important items
    """
    try:
        events = await _fetch_calendar_events(days_ahead=1, max_events=30)
    except Exception as e:
        return f"Error: Could not fetch calendar — {type(e).__name__}: {e}"
    
    if params.response_format == ResponseFormat.JSON:
        scored = [(e, _priority_score(e)) for e in events]
        scored.sort(key=lambda x: x[1])
        top = [{"event": e, "priority_score": s} for e, s in scored[:params.max_priorities]]
        return json.dumps({"priorities": top}, indent=2, default=str)
    
    return _format_priorities_md(events, params.max_priorities)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
