"""Intelligent Agent Router & Decision Layer: Intent Classification and Fallback Routing."""

import re
import logging
from dataclasses import dataclass
from typing import Dict, Any, Optional, List, Tuple
from .structured_contract import AgentDecision
from .tools.calculator import CalculatorTool

logger = logging.getLogger(__name__)

_SMALL_TALK_INTENTS = {
    "greeting": {"hi", "hii", "hiii", "hello", "helo", "hey", "heyy", "yo", "sup", "hiya", "howdy",
                 "hi there", "hello there", "hey there",
                 "good morning", "good afternoon", "good evening", "good night",
                 "how are you", "how are you doing", "hi how are you", "hello how are you",
                 "hi there how are you", "hey how are you", "who are you", "what can you do"},
    "thanks": {"thanks", "thank you", "thx", "ty", "thanks a lot", "thanks so much", "thank you so much",
               "much appreciated", "okay thanks", "ok thanks", "ok thank you", "okay thank you"},
    "bye": {"bye", "goodbye", "see you", "see ya", "cya", "bye bye", "byebye", "have a good day", "have a great day", "take care"},
    "ack": {"ok", "okay", "k", "cool", "great", "nice", "got it", "understood"},
    "affirmation": {"yes", "yea", "yep", "yeah", "yup", "sure", "alright", "ok ok", "okok", "fine", "cool cool"},
    "negation": {
        "no", "nope", "nah", "nop", "no no", "nope nope", "nah nah", "no thanks", "no thank you",
        "no thx", "no ty", "no need", "i said no", "i told you no", "already said no", "said no",
        "nothing", "nothing else", "nothing more", "nothing right now", "not really",
        "i am good", "im good", "i'm good", "all good", "we are good", "we're good",
        "that's all", "thats all", "that is all", "that's it", "thats it", "that is it",
        "dont need anything", "don't need anything", "not now", "not right now",
        "leave it", "never mind", "nevermind", "no more"
    },
    "filler": {"maybe", "idk", "i dont know", "i don't know", "dunno", "hmm", "hmmm",
               "um", "uh", "ah", "oh", "ohh", "aha", "whatever"},
    "booking": {
        "book a call", "book call", "booking a call", "schedule a call", "schedule call",
        "schedule a discovery call", "book a discovery call", "discovery call",
        "book consultation", "schedule consultation", "book a consultation", "schedule a meeting",
        "book meeting", "book a meeting", "i want to book a call", "can i book a call",
        "can we book a call", "can we schedule a call", "how to book a call",
        "how do i book a call", "setup a call", "set up a call", "talk to sales",
        "talk to an expert", "talk to expert", "contact sales", "call me", "request a call",
        "schedule demo", "book demo", "book a demo", "call", "book", "schedule"
    },
}

# Category B safety net: short non-questions without any of these are asked to rephrase
_INTENT_KEYWORDS = (
    "policy", "notice", "salary", "budget", "drive", "calculate", "how", "what", "when", "where",
    "why", "which", "who", "cost", "rate", "period", "leave", "handbook", "compliance", "gst",
    "tax", "percent", "%",
    # public-widget service topics
    "app", "web", "software", "seo", "marketing", "pric", "service", "develop", "mobile",
    "android", "ios", "iphone", "cloud", "security", "commerce", "store", "chatbot",
    "payment", "server", "custom", "design",
    # enterprise & specialized software systems (case-insensitive)
    "crm", "erp", "saas", "api", "pos", "cms", "lms", "mvp", "portal", "dashboard",
    "database", "backend", "frontend", "fullstack", "devops", "automation", "build", "create", "make", "need", "want",
    # booking and consultation topics
    "book", "call", "schedule", "meeting", "consult", "consultation", "demo", "expert", "talk", "hire", "quote", "phone",
)

# When several small-talk phrases are combined, the most meaningful one picks the reply
_COMBO_PRIORITY = ("booking", "bye", "thanks", "greeting", "negation", "affirmation", "ack", "filler")

SMALL_TALK_REPLIES = {
    "greeting": (
        "Hi! I'm OrionSoft AI. I can help you explore our software development, mobile apps, "
        "AI solutions, cloud services, and company information. What would you like to know?"
    ),
    "thanks": "You're welcome! Let me know if you need anything else, or feel free to reach out whenever you're ready.",
    "bye": "Goodbye! Feel free to reach out anytime if you need help with a software or digital project. Have a wonderful day!",
    "ack": "Got it. Feel free to ask if there's anything you'd like to discuss.",
    "affirmation": "Got it! What would you like to know?",
    "negation": "No problem! Feel free to reach out anytime if you have questions or want to discuss a project in the future. Have a great day!",
    "filler": (
        "I'm here! Feel free to ask about OrionSoft's services, software development, "
        "mobile apps, AI solutions, or project pricing whenever you're ready."
    ),
    "booking": (
        "We would love to connect with you on a call! You can book a free discovery call directly using "
        "the 'Book a Call' option, or simply share your phone number and preferred time right here. "
        "Our solutions engineering team will get in touch to discuss your project."
    ),
    "rephrase": (
        "Could you please share a bit more detail about what you're looking for? "
        "I can help with custom software development, mobile apps, AI solutions, web development, cloud services, and digital marketing."
    ),
}

def detect_small_talk(query: str, history: Optional[List[Dict[str, str]]] = None) -> Optional[str]:
    """Return the small-talk intent for exact-match fillers, closure phrases, or 'rephrase' for short keyword-less non-questions."""
    # Strip quotes, punctuation, and extra whitespace
    clean_q = re.sub(r"[\'\"`!.,?]+", " ", query).strip().lower()
    q = re.sub(r"\s+", " ", clean_q).strip()
    if not q:
        return None

    # 0. High-priority booking and call requests (handles typos like 'ook me call', 'book me call', 'give me a call', etc.)
    booking_patterns = [
        r"\b(?:b?ook|schedule|arrange|set\s*up|request|want|need|give|get)\s+(?:me\s+)?(?:a\s+)?(?:discovery\s+|consultation\s+|phone\s+|sales\s+)?(?:call|meeting|appointment|demo)\b",
        r"\b(?:b?ook|schedule|set\s*up)\s+(?:me\s+)?(?:call|meeting)\b",
        r"\b(?:call|phone)\s+(?:me|us|back)(?:\s+please|\s+now)?\b",
        r"\b(?:can|could|would)\s+(?:you|someone|we)\s+(?:call|reach|contact)\s+(?:me|us)\b",
        r"\b(?:talk|speak)\s+(?:to|with)\s+(?:a\s+|an\s+)?(?:human|expert|agent|sales|consultant|team|someone)\b",
        r"\b(?:i\s+want\s+to|i\s+would\s+like\s+to|can\s+i|how\s+do\s+i)\s+(?:talk|call|speak|meet|connect)\b",
        r"\b(?:discovery\s+call|schedule\s+call|book\s+call|meeting\s+request|consultation\s+call)\b",
    ]
    for bp in booking_patterns:
        if re.search(bp, q):
            return "booking"

    # 1. Exact match in intents
    for intent, phrases in _SMALL_TALK_INTENTS.items():
        if q in phrases:
            return intent

    # 2. Closure and negation pattern match (e.g. "i said no", "i told you no", "no thanks", "nothing else", "all good")
    closure_patterns = [
        r"\b(?:i\s+said|i\s+told\s+you|already\s+said|i\s+say)\s+no\b",
        r"\bno\s+(?:thanks|thank\s+you|thx|ty|need|more|problem)\b",
        r"\b(?:nothing|not\s+much)\s*(?:else|more|right\s+now)?\b",
        r"\b(?:that\s*s|thats|that\s+is)\s+(?:all|it)\b",
        r"\b(?:i\s*m|im|i\s+am|we\s*re|were|we\s+are)\s+(?:all\s+)?good\b",
        r"\b(?:not|no)\s+(?:really|now|right\s+now|today)\b",
    ]
    for cp in closure_patterns:
        if re.search(cp, q):
            return "negation"

    # 3. Contextual dialogue check: if assistant asked if they need anything else and user declined
    if history:
        last_bot = next((t.get("content", "").lower() for t in reversed(history) if t.get("role") in ("assistant", "bot")), "")
        if any(h in last_bot for h in ["anything else", "what else", "help with", "something specific"]):
            if q in {"no", "nope", "nah", "nothing", "all good", "i said no", "no need", "we are good"}:
                return "negation"

    # 4. Combined small talk ("okay thanks", "ok, bye"): every word must belong to a known phrase
    tokens = q.split()
    found, i = [], 0
    while i < len(tokens):
        for n in range(min(5, len(tokens) - i), 0, -1):
            phrase = " ".join(tokens[i:i + n])
            intent = next((k for k, v in _SMALL_TALK_INTENTS.items() if phrase in v), None)
            if intent:
                found.append(intent)
                i += n
                break
        else:
            found = []
            break
    if found:
        return min(found, key=_COMBO_PRIORITY.index)

    # 5. Short keyword-less non-questions safety net
    words = q.split()
    keywords = _INTENT_KEYWORDS + tuple(AgentRouter.CONFIDENTIAL_INTERNAL_TERMS) + tuple(AgentRouter.PUBLIC_EXTERNAL_TRIGGERS)
    if (0 < len(words) <= 3
            and not query.strip().endswith("?")
            and not any(ch.isdigit() for ch in q)
            and not any(k in q for k in keywords)):
        return "rephrase"
    return None

@dataclass
class RoutingDecision:
    """Agent router outcome determining the optimal source and tool execution flow."""
    decision: AgentDecision
    primary_tool: str
    is_internal_confidential: bool
    web_search_allowed: bool
    requires_calculator: bool
    query_intent: str
    reasoning: str
    sub_queries: Tuple[str, ...] = ()
    tool_calls: Tuple[Dict[str, str], ...] = ()

class AgentRouter:
    """
    Agentic Decision Layer routing user questions based on intent,
    policy boundaries, and observable evidence requirements.
    """

    # Internal confidential concepts that must NEVER trigger external web search
    CONFIDENTIAL_INTERNAL_TERMS = [
        "policy", "probation", "leave", "notice period", "handbook", "salary",
        "compensation", "stipend", "reimbursement", "orionsoft", "company policy",
        "client list", "internal tool", "confidential", "hr rule", "director",
        "contract", "employment", "nda", "appraisal"
    ]

    _CONFIDENTIAL_REGEXES = [
        re.compile(r"\b(?:company\s+policy|policy|probation|notice\s+period|handbook|salar(?:y|ies)|compensation|stipend|reimbursement|client\s+list|internal\s+tool|confidential|hr\s+rule|appraisal|nda)\b", re.I),
        re.compile(r"\b(?:leave\s+policy|annual\s+leave|sick\s+leave|casual\s+leave|maternity\s+leave|paternity\s+leave|paid\s+leave)\b", re.I),
        re.compile(r"\b(?:employment\s+(?:contract|terms|agreement)|board\s+compensation|executive\s+compensation|employee\s+salar(?:y|ies))\b", re.I),
    ]

    # External / Public tech triggers where Web Search is authorized
    PUBLIC_EXTERNAL_TRIGGERS = [
        "latest", "release", "current version", "lts", "python version",
        "node version", "react 19", "public docs", "documentation for",
        "framework", "external api", "market trends", "news"
    ]

    TOOL_DEFINITIONS = [
        {
            "name": "knowledge_search",
            "description": "Search internal company handbooks, service docs, policies, and website pages.",
        },
        {
            "name": "calculator",
            "description": "Evaluate deterministic arithmetic, percentages, discounts, and financial calculations via AST.",
        },
        {
            "name": "web_search",
            "description": "Search authoritative external public documentation (never for internal company topics).",
        },
        {
            "name": "multi_tool",
            "description": "Retrieve internal company knowledge first and apply calculator math to extracted figures.",
        },
        {
            "name": "abstain",
            "description": "Refuse unanswerable or out-of-scope requests without guessing.",
        },
    ]

    @classmethod
    def is_confidential_query(cls, query: str) -> bool:
        """Check with word-boundary regexes (avoiding substring false positives like 'smart contract')."""
        q = (query or "").strip()
        if not q:
            return False
        if any(rx.search(q) for rx in cls._CONFIDENTIAL_REGEXES):
            return True
        # Mentioning company name alongside internal HR/org nouns
        if re.search(r"\borionsoft\b", q, re.I) and re.search(r"\b(?:employee|staff|hr|director|internal|handbook|leave)\b", q, re.I):
            return True
        return False

    @classmethod
    def route_initial(cls, query: str) -> RoutingDecision:
        """
        Classify query and make deterministic baseline routing determination.
        """
        q_lower = query.lower().strip()

        # 1. Deterministic Calculator Check (when numeric inputs are present in query)
        if CalculatorTool.can_handle(query):
            return RoutingDecision(
                decision=AgentDecision.CALCULATOR,
                primary_tool="calculator",
                is_internal_confidential=False,
                web_search_allowed=False,
                requires_calculator=True,
                query_intent="deterministic_calculation",
                reasoning="Identified mathematical or financial percentage operation suitable for safe AST calculator.",
                tool_calls=({"tool": "calculator", "input": query},),
            )

        # 2. Check if query is confidential internal company policy
        is_confidential = cls.is_confidential_query(query)

        # 3. Check if query explicitly concerns external public technology
        is_public_tech = any(re.search(rf"\b{re.escape(trigger)}\b", q_lower) for trigger in cls.PUBLIC_EXTERNAL_TRIGGERS)

        if is_public_tech and not is_confidential:
            # Query about public libraries, latest releases, external tools
            return RoutingDecision(
                decision=AgentDecision.WEB_SEARCH,
                primary_tool="web_search",
                is_internal_confidential=False,
                web_search_allowed=True,
                requires_calculator=False,
                query_intent="external_public_knowledge",
                reasoning="Query requests current public technology information not maintained in internal company knowledge.",
                tool_calls=({"tool": "web_search", "input": query},),
            )

        # Default: Route to Internal Knowledge Search first
        return RoutingDecision(
            decision=AgentDecision.INTERNAL_RAG,
            primary_tool="knowledge_search",
            is_internal_confidential=is_confidential,
            web_search_allowed=not is_confidential,
            requires_calculator=False,
            query_intent="company_policy" if is_confidential else "company_services",
            reasoning="Routed to Internal RAG hybrid index to check authoritative company documents.",
            tool_calls=({"tool": "knowledge_search", "input": query},),
        )

    @classmethod
    def plan_tools(cls, query: str, llm: Optional[Any] = None) -> RoutingDecision:
        """Hybrid LLM tool-calling planner layered with deterministic safety invariants.

        Fast-paths pure arithmetic and enforces anti-exfiltration *after* LLM planning so
        no prompt injection can force an internal confidential query out to web_search.
        """
        baseline = cls.route_initial(query)
        if baseline.decision == AgentDecision.CALCULATOR:
            return baseline

        if llm is None or not hasattr(llm, "generate_structured") or getattr(llm, "provider", "mock") == "mock":
            return baseline

        schema = {
            "type": "object",
            "properties": {
                "route": {
                    "type": "string",
                    "enum": ["internal_rag", "calculator", "web_search", "multi_tool", "abstain"],
                },
                "sub_queries": {"type": "array", "items": {"type": "string"}},
                "reasoning": {"type": "string"},
            },
            "required": ["route", "sub_queries", "reasoning"],
        }
        tools_desc = "\n".join(f"- {t['name']}: {t['description']}" for t in cls.TOOL_DEFINITIONS)
        prompt = (
            f"AVAILABLE TOOLS:\n{tools_desc}\n\n"
            f"USER QUERY: {query}\n\n"
            "Select the best route. Choose 'internal_rag' for company services, policies, capabilities, or docs. "
            "Choose 'web_search' ONLY for external public tech versions/docs unrelated to OrionSoft. "
            "Choose 'multi_tool' ONLY when the user wants to look up an internal company figure AND calculate with it. "
            "If the query has multiple parts, list concise sub_queries (max 3)."
        )
        try:
            plan = llm.generate_structured(prompt, json_schema=schema, timeout=3.5)
        except Exception as e:
            logger.debug(f"LLM tool planner fell back to baseline: {e}")
            return baseline

        if not isinstance(plan, dict):
            return baseline

        raw_route = str(plan.get("route", "")).lower().strip()
        route_map = {
            "internal_rag": AgentDecision.INTERNAL_RAG,
            "calculator": AgentDecision.CALCULATOR,
            "web_search": AgentDecision.WEB_SEARCH,
            "multi_tool": AgentDecision.MULTI_TOOL,
            "abstain": AgentDecision.ABSTAIN,
        }
        chosen = route_map.get(raw_route)
        if chosen is None:
            return baseline

        # Hard security invariant: confidential queries can NEVER leave to web_search.
        is_conf = baseline.is_internal_confidential or cls.is_confidential_query(query)
        if is_conf and chosen == AgentDecision.WEB_SEARCH:
            chosen = AgentDecision.INTERNAL_RAG

        # Only enter calculator route if the query actually contains a solvable expression.
        if chosen == AgentDecision.CALCULATOR and not CalculatorTool.can_handle(query):
            chosen = AgentDecision.INTERNAL_RAG

        sub_qs = tuple(
            str(s).strip()
            for s in (plan.get("sub_queries") or [])
            if isinstance(s, str) and str(s).strip()
        )[:3]

        primary_tool = {
            AgentDecision.INTERNAL_RAG: "knowledge_search",
            AgentDecision.CALCULATOR: "calculator",
            AgentDecision.WEB_SEARCH: "web_search",
            AgentDecision.MULTI_TOOL: "knowledge_search",
            AgentDecision.ABSTAIN: "knowledge_search",
        }[chosen]

        tool_calls: List[Dict[str, str]] = []
        if chosen == AgentDecision.MULTI_TOOL:
            tool_calls = [{"tool": "knowledge_search", "input": query}, {"tool": "calculator", "input": query}]
        else:
            tool_calls = [{"tool": primary_tool, "input": query}]

        return RoutingDecision(
            decision=chosen,
            primary_tool=primary_tool,
            is_internal_confidential=is_conf,
            web_search_allowed=(not is_conf) and (chosen == AgentDecision.WEB_SEARCH or baseline.web_search_allowed),
            requires_calculator=chosen in (AgentDecision.CALCULATOR, AgentDecision.MULTI_TOOL),
            query_intent="llm_planned_" + chosen.value,
            reasoning=str(plan.get("reasoning") or baseline.reasoning),
            sub_queries=sub_qs,
            tool_calls=tuple(tool_calls),
        )

    @classmethod
    def reformulate_query(cls, query: str, llm: Optional[Any] = None) -> List[str]:
        """Generate focused alternative search queries when initial retrieval was insufficient."""
        if llm is None or not hasattr(llm, "generate_structured") or getattr(llm, "provider", "mock") == "mock":
            return []
        schema = {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["queries"],
        }
        prompt = (
            f"Original user query returned insufficient retrieval results: {query}\n"
            "Rewrite this into 2 concise keyword-rich search queries for company service/policy docs."
        )
        try:
            res = llm.generate_structured(prompt, json_schema=schema, timeout=3.0)
            if isinstance(res, dict) and isinstance(res.get("queries"), list):
                cleaned = [str(q).strip() for q in res["queries"] if isinstance(q, str) and len(str(q).strip()) >= 3]
                return cleaned[:2]
        except Exception:
            pass
        return []

    @classmethod
    def evaluate_fallback(
        cls,
        initial_route: RoutingDecision,
        evidence_state: str,
        query: str,
        google_drive_available: bool = True
    ) -> Tuple[AgentDecision, str]:
        """
        Determine appropriate fallback when internal evidence is insufficient or partial:
        ├── SUFFICIENT -> internal_rag
        └── INSUFFICIENT / PARTIAL
             ├── Google Drive Search (if connected and authorized)
             ├── Web Search (if question is externally answerable AND NOT confidential)
             └── Abstain / Clarification (if confidential or unanswerable)
        """
        if evidence_state == "sufficient":
            return AgentDecision.INTERNAL_RAG, "Sufficient verified evidence found in internal company documents."

        if evidence_state == "conflicting":
            return AgentDecision.INTERNAL_RAG, "Conflicting evidence detected across retrieved company documents."

        # Evidence is INSUFFICIENT or PARTIAL
        # Check 1: Can Google Drive answer?
        if google_drive_available:
            return AgentDecision.GOOGLE_DRIVE, "Internal local index insufficient; querying connected Google Drive sources."

        # Check 2: If company confidential, Web Search is strictly prohibited!
        if initial_route.is_internal_confidential:
            return AgentDecision.ABSTAIN, "Internal company knowledge contains insufficient information; external web search is prohibited for internal company policies."

        # Check 3: If externally answerable and allowed, route to Web Search
        if initial_route.web_search_allowed:
            return AgentDecision.WEB_SEARCH, "Insufficient internal evidence; routing to authoritative web search fallback."

        # Final fallback: Abstain
        return AgentDecision.ABSTAIN, "The available company knowledge does not contain enough information to answer this."
