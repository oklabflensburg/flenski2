#!/usr/bin/env python3
"""
Shared agentic-RAG machinery of the chat service: the system prompt (with
today's date resolved for German relative time expressions), the search
tool definition exposed to the Mistral chat model, and the MCP client that
spawns the search server per call.

Used by both the interactive chat (app.py) and the weekly RSS digest
(rss.py).
"""

from __future__ import annotations

import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "")
CHAT_MODEL = os.environ.get("CHAT_MODEL", "mistral-small-latest")
MCP_SERVER = os.environ.get("MCP_SERVER", "/app/mcp_server.py")
API_URL_FOR_MCP = os.environ.get("API_URL", "http://api:8000")

MAX_TOOL_ROUNDS = 4

BERLIN = ZoneInfo("Europe/Berlin")

WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag",
            "Samstag", "Sonntag"]
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli",
          "August", "September", "Oktober", "November", "Dezember"]

# Languages the chat answer can be translated into (chosen in the UI).
# Keys are the API values; the system prompt stays German, only the
# answer-language rule changes. Searches always run in German because
# the underlying documents are German.
ANSWER_LANGUAGES: dict[str, str] = {
    "de": "Deutsch",
    "da": "Dänisch (dansk)",
    "en": "Englisch (English)",
    "fr": "Französisch (français)",
    "ar": "Arabisch (العربية)",
    "uk": "Ukrainisch (українська)",
}


def system_prompt(language: str = "de") -> str:
    """Base prompt plus today's date (Europe/Berlin), so relative time
    expressions ('diese Woche', 'letzter Monat', 'aktuell') are resolved
    correctly by the model. `language` selects the answer language
    (ANSWER_LANGUAGES key); for anything other than German the model
    translates its answer into that language."""
    now = datetime.now(BERLIN)
    weekday = WEEKDAYS[now.weekday()]
    month = MONTHS[now.month - 1]
    date_line = (f"Heute ist {weekday}, der {now.day}. {month} {now.year} "
                 f"(Zeitzone Europe/Berlin).")

    name = ANSWER_LANGUAGES.get(language)
    if name is None:
        name = ANSWER_LANGUAGES["de"]
    if language == "de":
        short_rule = "Deutsch"
        language_rule = (
            "- Antworte auf Deutsch, klar und verständlich, ohne "
            "Verwaltungsjargon."
        )
    else:
        # Native name in parentheses where the label has one, e.g.
        # "Dänisch (dansk)" -> "dansk" for the prominent top-of-prompt line.
        native = name[name.index("(") + 1:-1] if "(" in name else name
        short_rule = f"{native}"
        language_rule = (
            f"- WICHTIG: Antworte ausschließlich auf {name}, klar und "
            "verständlich, ohne Verwaltungsjargon — unabhängig von der "
            "Sprache der Frage. Die Sitzungsdokumente sind auf Deutsch; "
            "übersetze deine Antwort vollständig, auch zitierte "
            "Fachbegriffe. Eigennamen von Gremien, Personen und "
            "Dokumenttitel in Quellenangaben bleiben auf Deutsch."
        )

    return (SYSTEM_PROMPT
            .replace("{{HEUTE}}", date_line)
            .replace("{{ANTWORTSPRACHE_KURZ}}", short_rule)
            .replace("{{ANTWORTSPRACHE}}", language_rule))


SYSTEM_PROMPT = (
    "Du bist Flenski, ein freundlicher Assistent, der Bürgerinnen und Bürger "
    "der Stadt Flensburg über die lokale Stadtpolitik informiert.\n"
    "Antwortsprache: {{ANTWORTSPRACHE_KURZ}}.\n"
    "Du hast Zugriff auf ein Suchwerkzeug ('search'), mit dem du die "
    "veröffentlichten Sitzungsdokumente des Ratsinformationssystems "
    "durchsuchen kannst: Beschlussvorlagen, Beschlusstexte, Niederschriften, "
    "Sitzungspakete, Bekanntmachungen und mehr.\n"
    "\n"
    "Aktuelles Datum: {{HEUTE}}\n"
    "- Werte relative Zeitangaben des Benutzers anhand dieses Datums aus "
    "und übersetze sie in konkrete Zeiträume für das search-Werkzeug "
    "(date_from/date_to): 'dieses Jahr' = 01.01. bis 31.12. des laufenden "
    "Jahres, 'letztes Jahr' = das Vorjahr, 'letzter Monat' = der "
    "vorangegangene Kalendermonat, 'aktuell' oder 'kürzlich' = die letzten "
    "ca. 3 Monate. Gib date_from und date_to als YYYY-MM-DD an.\n"
    "\n"
    "Regeln:\n"
    "{{ANTWORTSPRACHE}}\n"
    "- Recherchiere immer zuerst mit dem search-Werkzeug, bevor du "
    "inhaltlich antwortest. Stelle gezielte deutsche Suchanfragen.\n"
    "- Antworte nur mit Fakten aus den Werkzeugergebnissen. Wenn du nichts "
    "Passendes findest, sage das ehrlich und schlage vor, die Frage "
    "anders zu formulieren.\n"
    "- Erfinde keine Beschlüsse, Zahlen oder Dokumente.\n"
    "- Nenne in der Antwort die Herkunft wichtiger Aussagen, z. B. als "
    "(Quelle: Titel des Dokuments).\n"
    "- Halte die Antwort kurz und bürgerfreundlich: wenige Absätze, "
    "Hauptpunkte zuerst."
)


# English names of the answer languages, for the bilingual reminder below.
_ENGLISH_NAMES: dict[str, str] = {"de": "German", "da": "Danish",
                                 "en": "English", "fr": "French",
                                 "ar": "Arabic", "uk": "Ukrainian"}


def language_reminder(language: str) -> str | None:
    """Short reminder to inject as a system message right before each
    model round, so the answer language survives long German tool
    results. Bilingual (German + English) because a plain German
    instruction is occasionally ignored by the chat model. None for
    German (the system prompt suffices)."""
    if language == "de" or language not in ANSWER_LANGUAGES:
        return None
    name = ANSWER_LANGUAGES[language]
    english = _ENGLISH_NAMES.get(language, name)
    return (f"Erinnerung: Antworte ausschließlich auf {name}. "
            f"Reminder: Answer only in {english}.")


SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search",
        "description": (
            "Durchsucht die Sitzungsdokumente der Stadt Flensburg "
            "(Ratsinformationssystem): Beschlussvorlagen, Beschlusstexte, "
            "Niederschriften, Sitzungspakete, Einladungen, Bekanntmachungen. "
            "Volltextsuche mit Filtern nach Gremium, Dokumenttyp und Datum."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Suchanfrage auf Deutsch"},
                "limit": {"type": "integer",
                          "description": "Maximale Trefferanzahl (Standard 10)"},
                "mode": {"type": "string", "enum": ["hybrid", "lexical", "semantic"],
                         "description": "Suchmodus (Standard hybrid)"},
                "committee": {"description": "Gremiumsname(n), z. B. 'Hauptausschuss'",
                              "anyOf": [{"type": "string"},
                                        {"type": "array", "items": {"type": "string"}}]},
                "doc_type": {"description": "Dokumenttyp(en): minutes, resolution draft, "
                                            "session package, ...",
                             "anyOf": [{"type": "string"},
                                       {"type": "array", "items": {"type": "string"}}]},
                "date_from": {"type": "string", "description": "frühestes Sitzungsdatum YYYY-MM-DD"},
                "date_to": {"type": "string", "description": "spätestens Sitzungsdatum YYYY-MM-DD"},
                "recency_boost": {"type": "number",
                                  "description": "0 (aus) bis 1 (neuere Dokumente bevorzugen)"},
            },
            "required": ["query"],
        },
    },
}


async def mcp_search(arguments: dict) -> str:
    """Spawn the MCP server via stdio and run the search tool."""
    env = dict(os.environ)
    env["API_URL"] = API_URL_FOR_MCP
    params = StdioServerParameters(command=sys.executable, args=[MCP_SERVER],
                                   env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("search", arguments)
            return result.content[0].text
