"""06_HYBRID_RETRIEVAL: Query Understanding, Reciprocal Rank Fusion (RRF) & Reranking."""

import re
import difflib
import importlib
import logging
from dataclasses import dataclass, field
from typing import List, Dict, Any, Tuple, Optional, Callable

# Dynamic import of sibling numbered modules
_emb_mod = importlib.import_module(".04_embeddings_and_vector_db", package=__package__)
VectorStore = _emb_mod.VectorStore
EmbeddingProvider = _emb_mod.EmbeddingProvider
VectorResult = _emb_mod.VectorResult

_bm_mod = importlib.import_module(".05_bm25_index", package=__package__)
BM25Index = _bm_mod.BM25Index
BM25Result = _bm_mod.BM25Result

logger = logging.getLogger(__name__)

@dataclass
class RetrievedCandidate:
    """Unified retrieved chunk candidate with fusion and rerank scores."""
    chunk_id: str
    doc_id: str
    text: str
    fusion_score: float
    vector_score: float = 0.0
    bm25_score: float = 0.0
    rerank_score: float = 0.0
    metadata: Dict[str, Any] = field(default_factory=dict)

class QueryEngine:
    """Classifies user intent and generates keyword/semantic query variants."""

    INTENT_MAP = {
        "service_inquiry": ["service", "offer", "provide", "do you", "what do you", "help", "work with"],
        "app_development": ["app", "mobile", "android", "iphone", "zomato", "uber", "on demand", "tracking", "login"],
        "software_development": ["software", "custom", "booking", "inventory", "claims", "internal tool", "build", "crm", "erp", "saas", "portal", "dashboard"],
        "cloud_services": ["cloud", "aws", "google cloud", "migrate", "hosting", "server"],
        "cybersecurity": ["security", "cybersecurity", "hack", "threat", "protect", "secure", "vulnerability"],
        "ai_and_chatbot": ["ai", "chatbot", "generative", "automate", "recommend", "personalize", "machine learning"],
        "staff_augmentation": ["hire", "developer", "augmentation", "dedicated", "team member", "in house"],
        "seo_services": ["seo", "search engine", "ranking", "traffic", "google ranking", "organic"],
        "paid_advertising": ["ads", "google ads", "facebook ads", "paid", "campaign", "budget", "ppc"],
        "social_media": ["social media", "instagram", "facebook", "linkedin", "posting", "content creation"],
        "branding_design": ["logo", "brand", "branding", "design", "identity", "colors", "fonts"],
        "pricing_engagement": ["price", "cost", "package", "free call", "discovery call", "quote", "budget"],
        "technical_explanation": ["how", "architecture", "component", "difference", "compare", "vs"],
        "general_factual": ["what", "who", "where", "about", "company", "experience", "portfolio", "clients"]
    }

    GREETINGS = {
        "hi", "hello", "hey", "hola", "howdy", "greetings", "good morning",
        "good afternoon", "good evening", "good day", "sup", "yo", "wassup", "hiya"
    }
    FAREWELLS = {
        "bye", "goodbye", "see you", "see ya", "cya", "farewell", "take care",
        "have a good day", "have a nice day", "good night", "tata"
    }
    GRATITUDE = {
        "thanks", "thank you", "thx", "ty", "appreciate it", "much appreciated",
        "thank you so much", "thanks a lot"
    }
    IDENTITY_HELP = {
        "who are you", "what are you", "what can you do", "help", "help me", "how to use"
    }
    WELL_BEING = {
        "how are you", "how are you doing", "how are you today", "how are u",
        "how r u", "hows it going", "how is it going", "how do you do",
        "whats up", "what is up", "how is everything", "how are things"
    }

    @classmethod
    def detect_conversational(cls, query: str) -> Optional[str]:
        """Detect if query is purely conversational (greeting, farewell, gratitude, help, well-being)."""
        q = re.sub(r"[^\w\s]", " ", query.lower())
        q = re.sub(r"\s+", " ", q).strip()
        if not q:
            return None

        # 1. Well-being patterns (e.g., "how are you", "hi how are you", "hello how are you doing", "how r u")
        well_being_patterns = [
            r"\bhow\s+(are|r)\s+(you|u)\b",
            r"\bhow\s+are\s+things\b",
            r"\bhow\s*s\s+it\s+going\b",
            r"\bhow\s+is\s+it\s+going\b",
            r"\bhow\s+do\s+you\s+do\b",
            r"\bwhat\s*s\s+up\b",
            r"\bwhat\s+is\s+up\b"
        ]
        for pat in well_being_patterns:
            if re.search(pat, q):
                return "well_being"

        # 2. Identity / capability help
        identity_patterns = [
            r"\bwho\s+are\s+you\b",
            r"\bwhat\s+are\s+you\b",
            r"\bwhat\s+can\s+you\s+do\b",
            r"\bwho\s+made\s+you\b",
            r"\bwho\s+created\s+you\b"
        ]
        for pat in identity_patterns:
            if re.search(pat, q):
                return "identity_help"

        # 3. Gratitude
        if any(w in q.split() for w in ["thanks", "thank", "thx", "ty", "appreciate"]):
            return "gratitude"

        # 4. Farewell
        farewell_phrases = ["bye", "goodbye", "see you", "see ya", "cya", "farewell", "take care", "good night", "tata"]
        if any(f in q for f in farewell_phrases):
            return "farewell"

        # 5. Greetings (e.g., "hi", "hello", "hey", "good morning", "hi there")
        greeting_phrases = ["good morning", "good afternoon", "good evening", "good day"]
        greeting_words = {"hi", "hello", "hey", "hola", "howdy", "greetings", "sup", "yo", "wassup", "hiya"}
        
        # Check if entire query or leading phrase is a greeting without a business query attached
        words = q.split()
        if len(words) <= 4:
            if any(gp in q for gp in greeting_phrases):
                return "greeting"
            if any(w in greeting_words for w in words):
                return "greeting"

        return None

    SPELL_AND_SYNONYM_MAP = {
        # E-commerce / Online Stores
        "ecommes": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "e-commes": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "ecomm": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "ecom": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "e-comm": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "e-com": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "ecomerce": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "ecommerece": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "eccomerce": {"display": "e-commerce", "search": "ecommerce e-commerce online store"},
        "onlinestore": {"display": "online store", "search": "online store ecommerce"},
        "shopping site": {"display": "online store", "search": "online store ecommerce"},
        "shopping website": {"display": "online store", "search": "online store ecommerce"},

        # Websites
        "websit": {"display": "website", "search": "website websites"},
        "webiste": {"display": "website", "search": "website websites"},
        "websits": {"display": "websites", "search": "websites"},
        "webstie": {"display": "website", "search": "website websites"},
        "wbsite": {"display": "website", "search": "website websites"},

        # Mobile / Apps
        "androyd": {"display": "Android", "search": "android mobile app"},
        "andriod": {"display": "Android", "search": "android mobile app"},
        "andorid": {"display": "Android", "search": "android mobile app"},
        "iphne": {"display": "iPhone", "search": "iPhone iOS mobile app"},
        "iphn": {"display": "iPhone", "search": "iPhone iOS mobile app"},
        "moblie": {"display": "mobile", "search": "mobile app"},
        "mobl": {"display": "mobile", "search": "mobile app"},
        "appp": {"display": "app", "search": "app mobile"},
        "apss": {"display": "apps", "search": "apps mobile"},

        # Developers & Staffing
        "developper": {"display": "developer", "search": "developer developers hire staff"},
        "develoepr": {"display": "developer", "search": "developer developers hire staff"},
        "developr": {"display": "developer", "search": "developer developers hire staff"},
        "devloper": {"display": "developer", "search": "developer developers hire staff"},
        "programer": {"display": "developer", "search": "developer programmers"},
        "progammer": {"display": "developer", "search": "developer programmers"},
        "enginer": {"display": "engineer", "search": "engineer developer"},

        # Software
        "softare": {"display": "software", "search": "software custom application"},
        "softwar": {"display": "software", "search": "software custom application"},
        "softwaer": {"display": "software", "search": "software custom application"},
        "softwer": {"display": "software", "search": "software custom application"},

        # Pricing & Costs
        "pricng": {"display": "pricing", "search": "pricing cost budget estimate"},
        "prizing": {"display": "pricing", "search": "pricing cost budget estimate"},
        "priec": {"display": "pricing", "search": "pricing cost budget estimate"},
        "budgt": {"display": "budget", "search": "budget cost pricing estimate"},
        "expens": {"display": "expense", "search": "expense cost pricing"},

        # Security
        "secuirty": {"display": "security", "search": "security cybersecurity protect"},
        "securty": {"display": "security", "search": "security cybersecurity protect"},
        "secuity": {"display": "security", "search": "security cybersecurity protect"},
        "cybr": {"display": "cybersecurity", "search": "cybersecurity security protect"},

        # Chatbots & AI
        "chatbt": {"display": "chatbot", "search": "chatbot AI assistant"},
        "chabot": {"display": "chatbot", "search": "chatbot AI assistant"},
        "chatbto": {"display": "chatbot", "search": "chatbot AI assistant"},

        # Marketing & SEO
        "marketng": {"display": "marketing", "search": "marketing digital ads SEO"},
        "markting": {"display": "marketing", "search": "marketing digital ads SEO"},
        "markteing": {"display": "marketing", "search": "marketing digital ads SEO"},

        # Cloud & Servers
        "clowd": {"display": "cloud", "search": "cloud AWS Google Cloud hosting"},
        "cluod": {"display": "cloud", "search": "cloud AWS Google Cloud hosting"},
        "serivr": {"display": "server", "search": "server hosting cloud"},

        # Custom & Payments
        "custm": {"display": "custom", "search": "custom software development"},
        "custome": {"display": "custom", "search": "custom software development"},
        "paymnt": {"display": "payment", "search": "payment gateway Stripe Razorpay"},
        "pyament": {"display": "payment", "search": "payment gateway Stripe Razorpay"},

        # Enterprise Systems & Acronyms (case-insensitive normalization)
        "crm": {"display": "CRM", "search": "CRM custom customer relationship management software"},
        "erp": {"display": "ERP", "search": "ERP custom enterprise resource planning software"},
        "saas": {"display": "SaaS", "search": "SaaS cloud software platform web application"},
        "cms": {"display": "CMS", "search": "CMS content management system website"},
        "pos": {"display": "POS", "search": "POS point of sale billing system"}
    }

    CANONICAL_DOMAIN_TERMS = [
        "ecommerce", "commerce", "website", "websites", "software",
        "mobile", "android", "iphone", "ios", "application",
        "developer", "developers", "hiring", "augmentation", "cloud",
        "aws", "cybersecurity", "security", "pricing", "estimate",
        "chatbot", "ai", "seo", "marketing", "ads",
        "payment", "custom", "store", "online", "discovery", "crm", "erp", "saas", "portal", "dashboard"
    ]

    @classmethod
    def correct_spelling_and_synonyms(cls, query_text: str) -> Tuple[str, Optional[str]]:
        """Correct minor typos, expand search synonyms, and return (search_query, did_you_mean)."""
        tokens = query_text.split()
        search_tokens = []
        corrections = []
        for t in tokens:
            clean_t = re.sub(r"[^\w\-]", "", t.lower())
            if not clean_t:
                search_tokens.append(t)
                continue

            # 1. Direct dictionary match
            if clean_t in cls.SPELL_AND_SYNONYM_MAP:
                entry = cls.SPELL_AND_SYNONYM_MAP[clean_t]
                if isinstance(entry, dict):
                    search_tokens.append(entry["search"])
                    if clean_t.lower() != entry["display"].lower():
                        corrections.append(entry["display"])
                else:
                    search_tokens.append(entry)
                    if clean_t.lower() != entry.lower():
                        corrections.append(entry)
            # 2. Fuzzy match against canonical domain vocabulary
            elif len(clean_t) >= 4 and clean_t not in {"what", "when", "where", "with", "from", "have", "that", "this"}:
                close = difflib.get_close_matches(clean_t, cls.CANONICAL_DOMAIN_TERMS, n=1, cutoff=0.72)
                if close and close[0].lower() != clean_t.lower():
                    search_tokens.append(close[0])
                    corrections.append(close[0])
                else:
                    search_tokens.append(t)
            else:
                search_tokens.append(t)

        did_you_mean = corrections[0] if corrections else None
        return " ".join(search_tokens), did_you_mean

    @classmethod
    def expand_short_query(cls, query: str) -> str:
        """Expand keyword queries into natural questions for optimal semantic reranking."""
        q_lower = query.lower()
        words = q_lower.split()
        # If user already asked a natural sentence or question, check for specific on-demand verticals
        if any(w in words for w in ["do", "can", "how", "what", "is", "are", "will", "why", "i", "we", "you", "build", "create", "need"]):
            if any(k in q_lower for k in ["food", "driver", "courier", "dispatch"]):
                return f"{query} Can you build on-demand service apps like Zomato or Uber with live tracking and order matching?"
            return query

        if any(w in q_lower for w in ["ecomm", "store", "shop"]):
            return "Do you build ecommerce websites and online stores for products?"
        if any(w in q_lower for w in ["websit", "web"]):
            return "Do you build custom websites and web applications?"
        if any(w in q_lower for w in ["app", "mobil", "andro", "iphon"]):
            return "Do you build mobile apps for iPhone and Android?"
        if any(w in q_lower for w in ["crm"]):
            return "Do you build custom CRM systems and customer management tools?"
        if any(w in q_lower for w in ["erp"]):
            return "Do you build custom ERP systems and enterprise management software?"
        if any(w in q_lower for w in ["saas", "platform"]):
            return "Do you build SaaS platforms and cloud software applications?"
        if any(w in q_lower for w in ["portal", "dashboard"]):
            return "Do you build customer portals and business intelligence dashboards?"
        if any(w in q_lower for w in ["softwar", "custom"]):
            return "Do you build custom software and tools for businesses?"
        if any(w in q_lower for w in ["pric", "cost", "budg"]):
            return "How much does custom software, website or mobile app cost?"
        if any(w in q_lower for w in ["hire", "dev", "staff"]):
            return "Can I hire dedicated developers from your team?"
        if any(w in q_lower for w in ["cloud", "aws", "host"]):
            return "Do you help businesses move to the cloud like AWS or Google Cloud?"
        if any(w in q_lower for w in ["secu", "hack", "cyb"]):
            return "Do you offer cybersecurity and website protection services?"
        if any(w in q_lower for w in ["chat", "bot", "ai"]):
            return "Can you build an AI assistant or chatbot for our website?"
        if any(w in q_lower for w in ["seo", "rank"]):
            return "Do you offer SEO services to improve search ranking?"
        if any(w in q_lower for w in ["ad", "market", "social"]):
            return "Do you manage paid ads and digital marketing campaigns?"
        if any(w in q_lower for w in ["logo", "brand"]):
            return "Can you design a logo and build a complete brand identity?"

        return query

    @classmethod
    def process_query(cls, raw_query: str) -> Dict[str, Any]:
        """Analyze, spell-correct, clean, and classify user query."""
        cleaned = re.sub(r"[^\w\s\-\?\$\:\.]", " ", raw_query)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        # If query starts with greeting followed by question (e.g., 'Hi, can you build...'), strip greeting for search
        search_query = re.sub(r"^(hi|hello|hey|good\s+(morning|afternoon|evening))\b[\s\,]*", "", cleaned, flags=re.IGNORECASE).strip()
        if not search_query:
            search_query = cleaned

        # Intelligent spelling & domain synonym correction
        corrected_query, did_you_mean = cls.correct_spelling_and_synonyms(search_query)

        # Semantic natural expansion for short/keyword queries
        rerank_query = cls.expand_short_query(corrected_query)

        words = re.findall(r"\b[a-zA-Z0-9_\-\$]{2,}\b", corrected_query.lower())
        stop_words = {
            "what", "when", "where", "which", "who", "whom", "why", "how",
            "the", "and", "for", "with", "about", "is", "are", "can", "does"
        }
        keywords = [w for w in words if w not in stop_words and not w.isdigit()]

        q_lower = corrected_query.lower()
        detected_intent = "general_factual"
        for intent, triggers in cls.INTENT_MAP.items():
            if any(t in q_lower for t in triggers):
                detected_intent = intent
                break

        return {
            "raw_query": raw_query,
            "cleaned_query": search_query,
            "corrected_query": corrected_query,
            "rerank_query": rerank_query,
            "did_you_mean": did_you_mean,
            "keywords": keywords,
            "intent": detected_intent
        }

class HybridRetriever:
    """
    Combines dense vector search and sparse BM25 search using Reciprocal Rank Fusion (RRF)
    or Weighted Normalized Score Fusion.
    """

    def __init__(
        self,
        vector_store: VectorStore,
        bm25_index: BM25Index,
        embedder: EmbeddingProvider,
        fusion_method: str = "rrf",
        rrf_k: int = 60,
        vector_weight: float = 0.6,
        bm25_weight: float = 0.4
    ):
        self.vector_store = vector_store
        self.bm25_index = bm25_index
        self.embedder = embedder
        self.fusion_method = fusion_method.lower()
        self.rrf_k = rrf_k
        self.vector_weight = vector_weight
        self.bm25_weight = bm25_weight

    def retrieve(
        self,
        query: str,
        top_k: int = 10,
        filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[RetrievedCandidate]:
        """Execute dense vector + sparse BM25 search (with optional pre-filtering) and fuse candidate results."""
        # 1. Dense Vector Search
        q_vec = self.embedder.embed_query(query)
        v_results = self.vector_store.search(q_vec, top_k=top_k, filter_fn=filter_fn)

        # 2. Sparse BM25 Search
        b_results = self.bm25_index.search(query, top_k=top_k, filter_fn=filter_fn)

        if not v_results and not b_results:
            return []

        fusion_scores: Dict[str, float] = {}
        v_scores: Dict[str, float] = {}
        b_scores: Dict[str, float] = {}
        chunk_info: Dict[str, Dict[str, Any]] = {}

        # Collect chunk info and raw scores
        for rank, res in enumerate(v_results, start=1):
            v_scores[res.chunk_id] = res.score
            chunk_info[res.chunk_id] = {
                "doc_id": res.doc_id,
                "text": res.text,
                "metadata": res.metadata
            }

        for rank, res in enumerate(b_results, start=1):
            b_scores[res.chunk_id] = res.score
            if res.chunk_id not in chunk_info:
                chunk_info[res.chunk_id] = {
                    "doc_id": res.doc_id,
                    "text": res.text,
                    "metadata": res.metadata
                }

        # 3. Apply Score Fusion Strategy
        all_cids = list(chunk_info.keys())

        if self.fusion_method == "weighted":
            # Min-Max Normalization for scores
            max_v = max(v_scores.values()) if v_scores else 1.0
            min_v = min(v_scores.values()) if v_scores else 0.0
            range_v = (max_v - min_v) if (max_v - min_v) > 1e-6 else 1.0

            max_b = max(b_scores.values()) if b_scores else 1.0
            min_b = min(b_scores.values()) if b_scores else 0.0
            range_b = (max_b - min_b) if (max_b - min_b) > 1e-6 else 1.0

            for cid in all_cids:
                norm_v = (v_scores.get(cid, min_v) - min_v) / range_v if cid in v_scores else 0.0
                norm_b = (b_scores.get(cid, min_b) - min_b) / range_b if cid in b_scores else 0.0
                fusion_scores[cid] = (self.vector_weight * norm_v) + (self.bm25_weight * norm_b)
        else:
            # Reciprocal Rank Fusion (RRF)
            for rank, res in enumerate(v_results, start=1):
                fusion_scores[res.chunk_id] = fusion_scores.get(res.chunk_id, 0.0) + (1.0 / (self.rrf_k + rank))
            for rank, res in enumerate(b_results, start=1):
                fusion_scores[res.chunk_id] = fusion_scores.get(res.chunk_id, 0.0) + (1.0 / (self.rrf_k + rank))

        sorted_cids = sorted(fusion_scores.keys(), key=lambda cid: fusion_scores[cid], reverse=True)
        top_k = min(top_k, len(sorted_cids))

        return [
            RetrievedCandidate(
                chunk_id=cid,
                doc_id=chunk_info[cid]["doc_id"],
                text=chunk_info[cid]["text"],
                fusion_score=float(fusion_scores[cid]),
                vector_score=float(v_scores.get(cid, 0.0)),
                bm25_score=float(b_scores.get(cid, 0.0)),
                metadata=chunk_info[cid]["metadata"]
            )
            for cid in sorted_cids[:top_k]
        ]

    def expand_candidates(
        self,
        candidates: List[RetrievedCandidate],
        window: int = 1,
        max_chars: int = 1500,
        filter_fn: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> List[RetrievedCandidate]:
        """Expand reranked child chunks with neighboring context from the same document.

        Preserves the exact matched child text in ``metadata['matched_snippet']`` for citations,
        and avoids expanding a lower-ranked chunk whose neighborhood is already covered by a
        higher-ranked chunk from the same document.
        """
        if not candidates or not hasattr(self.vector_store, "get_context_window"):
            return candidates

        expanded: List[RetrievedCandidate] = []
        covered_windows: Dict[str, List[Tuple[int, int]]] = {}

        for c in candidates:
            meta = dict(getattr(c, "metadata", {}) or {})
            chunk_id = getattr(c, "chunk_id", "")
            c_idx = meta.get("chunk_index")

            if chunk_id.startswith(("live::", "website::")) or not isinstance(c_idx, int):
                expanded.append(c)
                continue

            doc_ranges = covered_windows.setdefault(c.doc_id, [])
            already_covered = any(lo <= c_idx <= hi for lo, hi in doc_ranges)
            if already_covered:
                continue

            window_text = self.vector_store.get_context_window(
                doc_id=c.doc_id,
                chunk_index=c_idx,
                window=window,
                max_chars=max_chars,
                filter_fn=filter_fn,
            )
            if window_text and len(window_text) > len(c.text):
                meta.setdefault("matched_snippet", c.text)
                meta["expanded_window"] = True
                doc_ranges.append((c_idx - window, c_idx + window))
                expanded.append(
                    RetrievedCandidate(
                        chunk_id=c.chunk_id,
                        doc_id=c.doc_id,
                        text=window_text,
                        fusion_score=c.fusion_score,
                        vector_score=c.vector_score,
                        bm25_score=c.bm25_score,
                        rerank_score=c.rerank_score,
                        metadata=meta,
                    )
                )
            else:
                doc_ranges.append((c_idx, c_idx))
                expanded.append(c)

        return expanded

class CrossEncoderReranker:
    """
    Reranks candidate query-document pairs using deep cross-attention
    or enhanced lexical-coverage scoring with phrase matching.
    """

    def __init__(self, model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"):
        self.model_name = model_name
        self._model = None
        try:
            from sentence_transformers import CrossEncoder
            try:
                self._model = CrossEncoder(model_name, local_files_only=True)
            except Exception:
                self._model = CrossEncoder(model_name)
            logger.info(f"Loaded CrossEncoder model: {model_name}")
        except Exception:
            self._model = None

    def rerank(self, query: str, candidates: List[RetrievedCandidate], top_n: int = 3) -> List[RetrievedCandidate]:
        """Rerank candidates and select top N chunks."""
        if not candidates:
            return []

        if self._model is not None:
            try:
                pairs = [[query, c.text] for c in candidates]
                scores = self._model.predict(pairs)
                for c, s in zip(candidates, scores):
                    c.rerank_score = float(s)
            except Exception as e:
                logger.warning(f"CrossEncoder inference failed ({e}). Falling back to lexical reranker.")
                self._lexical_rerank(query, candidates)
        else:
            self._lexical_rerank(query, candidates)

        candidates.sort(key=lambda c: c.rerank_score, reverse=True)
        return candidates[:top_n]

    @staticmethod
    def _lexical_score_text(query: str, text: str, fusion_score: float = 0.0) -> float:
        """Compute lexical overlap + exact/bigram phrase score for a query-text pair."""
        _stop = {"what", "when", "where", "which", "who", "whom", "why", "how", "the", "and", "for", "with", "are", "was", "were", "from", "that", "this", "your", "our"}
        q_lower = query.lower()
        raw_terms = [t for t in re.findall(r"\b[a-zA-Z0-9_\-]{3,}\b", q_lower)]
        q_terms = [t for t in raw_terms if t not in _stop] or raw_terms
        q_term_set = set(q_terms)
        doc_lower = text.lower()
        doc_term_set = set(re.findall(r"\b[a-zA-Z0-9_\-]{3,}\b", doc_lower))

        overlap = len(q_term_set.intersection(doc_term_set))
        coverage = (overlap / len(q_term_set)) if q_term_set else 0.0
        union_len = len(q_term_set.union(doc_term_set))
        jaccard = (overlap / union_len) if union_len > 0 else 0.0
        phrase_bonus = 0.4 if q_lower in doc_lower else 0.0
        bigram_bonus = 0.0
        if len(q_terms) >= 2:
            for i in range(len(q_terms) - 1):
                if f"{q_terms[i]} {q_terms[i+1]}" in doc_lower:
                    bigram_bonus += 0.15

        return round(coverage * 0.45 + jaccard * 0.15 + phrase_bonus + bigram_bonus + (fusion_score * 0.25), 4)

    @classmethod
    def _lexical_rerank(cls, query: str, candidates: List[RetrievedCandidate]):
        """Enhanced lexical & semantic overlap reranker."""
        for c in candidates:
            c.rerank_score = cls._lexical_score_text(query, c.text, fusion_score=c.fusion_score)


class ContextualCompressor:
    """2-Layer Contextual Compression Retriever (CCR) filter between Retriever and LLM.

    1. Dynamic Chunk Score Pruning: removes low-scoring distractors below floor/margin.
    2. Sub-Chunk Extraction: scores Q&A blocks or sentences with the local Cross-Encoder
       (or lexical fallback), keeping relevant units + adjacent qualifier/exception clauses.
    3. Optional Single-Call Batched LLM Compression ('llm' or 'hybrid' mode).
    """

    _QA_BLOCK_RE = re.compile(
        r"(?:^|\n)\s*(?:Q\d*|Question)\s*[:.)\-]\s*.+?(?=\n\s*(?:Q\d*|Question)\s*[:.)\-]|\Z)",
        re.DOTALL | re.IGNORECASE,
    )
    _QUALIFIER_RE = re.compile(
        r"^(?:however|except|unless|note|important|provided\s+that|subject\s+to|excluding|only\s+(?:if|for|when|during))\b",
        re.I,
    )

    def __init__(
        self,
        reranker: Optional[CrossEncoderReranker] = None,
        enabled: bool = True,
        mode: str = "local",
        min_chunk_score: float = -2.0,
        relative_score_margin: float = 6.5,
        sentence_threshold: float = 0.0,
        max_units_per_chunk: int = 4,
    ):
        self.reranker = reranker
        self.enabled = enabled
        self.mode = (mode or "local").lower()
        self.min_chunk_score = float(min_chunk_score)
        self.relative_score_margin = float(relative_score_margin)
        self.sentence_threshold = float(sentence_threshold)
        self.max_units_per_chunk = max(1, int(max_units_per_chunk))

    def _has_cross_encoder(self) -> bool:
        return bool(self.reranker is not None and getattr(self.reranker, "_model", None) is not None)

    def _prune_noise_chunks(self, candidates: List[RetrievedCandidate]) -> List[RetrievedCandidate]:
        """Drop trailing off-topic chunks before compression or LLM synthesis."""
        if not candidates:
            return []

        if self._has_cross_encoder():
            top_score = max(c.rerank_score for c in candidates)
            kept = []
            for c in candidates:
                if c.rerank_score < self.min_chunk_score:
                    continue
                if top_score > 1.0 and (top_score - c.rerank_score) > self.relative_score_margin:
                    continue
                kept.append(c)
            return kept

        # Lexical rerank scale (~0.0 to ~1.3)
        top_score = max(c.rerank_score for c in candidates)
        if top_score <= 0.0:
            return candidates
        floor = max(0.15, top_score * 0.35) if top_score >= 0.4 else 0.10
        return [c for c in candidates if c.rerank_score >= floor]

    @classmethod
    def _split_units(cls, text: str) -> List[str]:
        """Split a chunk into coherent Q&A pairs or sentences without breaking QA blocks."""
        clean = (text or "").strip()
        if not clean:
            return []
        qa_blocks = [b.strip() for b in cls._QA_BLOCK_RE.findall(clean) if len(b.strip()) >= 15]
        if len(qa_blocks) >= 2:
            return qa_blocks
        raw_units = [u.strip() for u in re.split(r"(?<=[.!?])\s+|\n+", clean) if len(u.strip()) >= 12]
        return raw_units or [clean]

    def _score_pairs(self, query: str, units: List[str]) -> List[float]:
        """Score sub-chunk units using the local CrossEncoder (or lexical fallback)."""
        if self._has_cross_encoder():
            try:
                pairs = [[query, u] for u in units]
                scores = self.reranker._model.predict(pairs)
                return [float(s) for s in scores]
            except Exception as exc:
                logger.warning(f"Compressor CrossEncoder scoring failed ({exc}); using lexical fallback.")
        return [CrossEncoderReranker._lexical_score_text(query, u) for u in units]

    def _compress_local(self, query: str, candidates: List[RetrievedCandidate]) -> List[RetrievedCandidate]:
        """Extract only query-relevant units (+ qualifier clauses) per chunk using local scoring."""
        chunk_units: List[Tuple[int, List[str]]] = []
        flat_units: List[str] = []
        flat_slices: List[Tuple[int, int]] = []

        for idx, c in enumerate(candidates):
            cid = getattr(c, "chunk_id", "")
            if cid == "website::contact-details" or len(c.text) <= 120:
                continue
            units = self._split_units(c.text)
            if len(units) <= 2:
                continue
            start = len(flat_units)
            flat_units.extend(units)
            flat_slices.append((idx, start))
            chunk_units.append((idx, units))

        scores_by_chunk: Dict[int, List[float]] = {}
        if flat_units:
            all_scores = self._score_pairs(query, flat_units)
            for (idx, units), (_, start) in zip(chunk_units, flat_slices):
                scores_by_chunk[idx] = all_scores[start:start + len(units)]

        threshold = self.sentence_threshold if self._has_cross_encoder() else 0.15
        out: List[RetrievedCandidate] = []

        for idx, c in enumerate(candidates):
            if idx not in scores_by_chunk:
                out.append(c)
                continue

            units = dict(chunk_units)[idx]
            u_scores = scores_by_chunk[idx]
            best_idx = max(range(len(u_scores)), key=lambda i: u_scores[i])

            # Keep units above threshold (always keep at least the single best unit in a surviving chunk)
            ranked_keep = sorted(
                [i for i, sc in enumerate(u_scores) if sc >= threshold],
                key=lambda i: u_scores[i],
                reverse=True,
            )[:self.max_units_per_chunk]
            keep_indices = set(ranked_keep) or {best_idx}

            # Preserve immediate qualifier/exception sentences following a kept unit
            for k in list(keep_indices):
                if k + 1 < len(units) and self._QUALIFIER_RE.search(units[k + 1]):
                    keep_indices.add(k + 1)

            compressed_text = "\n".join(units[i] for i in sorted(keep_indices))
            if not compressed_text:
                compressed_text = c.text

            meta = dict(getattr(c, "metadata", {}) or {})
            meta.setdefault("matched_snippet", c.text)
            meta["compressed"] = len(compressed_text) < len(c.text)
            meta["compression_ratio"] = round(len(compressed_text) / max(1, len(c.text)), 3)

            out.append(
                RetrievedCandidate(
                    chunk_id=c.chunk_id,
                    doc_id=c.doc_id,
                    text=compressed_text,
                    fusion_score=c.fusion_score,
                    vector_score=c.vector_score,
                    bm25_score=c.bm25_score,
                    rerank_score=c.rerank_score,
                    metadata=meta,
                )
            )
        return out

    def _compress_llm_batched(
        self,
        query: str,
        candidates: List[RetrievedCandidate],
        llm: Any,
    ) -> Optional[List[RetrievedCandidate]]:
        """Single batched structured-JSON LLM compression across all surviving chunks."""
        if not candidates or llm is None or not hasattr(llm, "generate_structured") or getattr(llm, "provider", "mock") == "mock":
            return None

        # Keep contact blocks untouched; index only compressible chunks
        pass_through: Dict[int, RetrievedCandidate] = {}
        batch_items: List[Tuple[int, RetrievedCandidate]] = []
        for idx, c in enumerate(candidates):
            if getattr(c, "chunk_id", "") == "website::contact-details":
                pass_through[idx] = c
            else:
                batch_items.append((idx, c))

        if not batch_items:
            return candidates

        schema = {
            "type": "object",
            "properties": {
                "extractions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "index": {"type": "integer"},
                            "relevant_excerpt": {"type": "string"},
                        },
                        "required": ["index", "relevant_excerpt"],
                    },
                }
            },
            "required": ["extractions"],
        }
        chunks_block = "\n\n".join(
            f"[Chunk {pos}] (doc={c.doc_id}):\n{c.text[:1400]}"
            for pos, (_, c) in enumerate(batch_items)
        )
        prompt = (
            f"USER QUERY: {query}\n\n"
            f"CANDIDATE CHUNKS:\n{chunks_block}\n\n"
            "For each chunk index, copy verbatim ONLY the sentences/facts relevant to answering USER QUERY "
            "(preserving any conditions, exceptions, or numbers). If nothing in a chunk is relevant, return 'NONE'."
        )
        try:
            res = llm.generate_structured(prompt, json_schema=schema, timeout=3.5)
        except Exception as exc:
            logger.debug(f"Batched LLM compression failed; falling back to local: {exc}")
            return None

        if not isinstance(res, dict) or not isinstance(res.get("extractions"), list):
            return None

        extracted_by_pos: Dict[int, str] = {}
        for item in res["extractions"]:
            if isinstance(item, dict) and isinstance(item.get("index"), int):
                extracted_by_pos[item["index"]] = str(item.get("relevant_excerpt", "")).strip()

        out_map: Dict[int, RetrievedCandidate] = dict(pass_through)
        for pos, (orig_idx, c) in enumerate(batch_items):
            excerpt = extracted_by_pos.get(pos, c.text)
            if not excerpt or excerpt.upper() == "NONE":
                continue
            meta = dict(getattr(c, "metadata", {}) or {})
            meta.setdefault("matched_snippet", c.text)
            meta["compressed"] = True
            meta["compression_method"] = "llm_batched"
            out_map[orig_idx] = RetrievedCandidate(
                chunk_id=c.chunk_id,
                doc_id=c.doc_id,
                text=excerpt,
                fusion_score=c.fusion_score,
                vector_score=c.vector_score,
                bm25_score=c.bm25_score,
                rerank_score=c.rerank_score,
                metadata=meta,
            )

        return [out_map[i] for i in sorted(out_map.keys())]

    def compress(
        self,
        query: str,
        candidates: List[RetrievedCandidate],
        llm: Optional[Any] = None,
    ) -> List[RetrievedCandidate]:
        """Filter noisy chunks and compress surviving chunks to query-relevant evidence."""
        if not self.enabled or not candidates:
            return candidates

        pruned = self._prune_noise_chunks(candidates)
        if not pruned:
            return []

        if self.mode == "llm":
            llm_out = self._compress_llm_batched(query, pruned, llm)
            if llm_out is not None:
                return llm_out
            return self._compress_local(query, pruned)

        local_out = self._compress_local(query, pruned)
        if self.mode == "hybrid" and local_out:
            llm_out = self._compress_llm_batched(query, local_out, llm)
            if llm_out is not None:
                return llm_out
        return local_out
