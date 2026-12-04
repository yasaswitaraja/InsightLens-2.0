import io
import json
import os
import re
import unicodedata
import logging
import uuid
from urllib.parse import urlparse
from xml.sax.saxutils import escape

from sqlalchemy import text
logger = logging.getLogger(__name__)
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_groq import ChatGroq
from langchain_text_splitters import RecursiveCharacterTextSplitter
from .loaders import (
    extract_video_id,
    get_youtube_transcript,
    load_pdf_documents,
    load_url_documents,
    load_transcript_documents,
    load_file_documents,
    youtube_watch_url,
)


class InsightEngine:
    def __init__(self):
        if not os.getenv("GROQ_API_KEY"):
            raise RuntimeError(
                "GROQ_API_KEY is not configured on the backend."
            )

        if not os.getenv("GEMINI_API_KEY"):
            raise RuntimeError(
                "GEMINI_API_KEY is not configured on the backend."
            )

        self.llm = ChatGroq(
            model=os.getenv(
                "GROQ_MODEL",
                "openai/gpt-oss-120b",
            ),
            temperature=0,
            max_tokens=3000,
        )

        self.embeddings = GoogleGenerativeAIEmbeddings(
            model = os.getenv(
        "GEMINI_EMBEDDING_MODEL",
        "gemini-embedding-001",
    ),
    google_api_key=os.getenv("GEMINI_API_KEY"),
)

        self.vector_store = None
        self.sources = []
        self.chunks = []
        self.summary = ""
        self.key_points = []
        self.findings = []
        self.concepts = []
        self.charts = []
        self.qa_history = []
        self.comparison = None

    @property
    def primary_source(self):
        return self.sources[0] if self.sources else None

    @staticmethod
    def _clean_report_text(value):
        """Normalize text before displaying or exporting it."""
        if value is None:
            return ""
        text = str(value)

    # Replace common Unicode punctuation with PDF-safe equivalents.
        replacements = {
            "\u2010": "-",  # hyphen
            "\u2011": "-",  # non-breaking hyphen
            "\u2012": "-",  # figure dash
            "\u2013": "-",  # en dash
            "\u2014": "-",  # em dash
            "\u2212": "-",  # minus sign
            "\u25a0": "-",  # black square
            "\u25aa": "-",  # small black square
            "\u2022": "-",  # bullet
            "\u00a0": " ",  # non-breaking space
            "\ufeff": "",   # byte-order mark
        }

        for old_char, new_char in replacements.items():
            text = text.replace(old_char, new_char)

        # Normalize Unicode characters consistently.
        text = unicodedata.normalize("NFKC", text)


        # Remove control characters while preserving whitespace.
        text = "".join(
            char
            for char in text
            if char in "\n\t" or unicodedata.category(char)[0] != "C"
        )
         # Ensure remaining text is compatible with ReportLab's Helvetica font.
        text = text.encode("cp1252", errors="replace").decode("cp1252")

        return text


    def _rebuild_vector_store(self, new_chunks):
        """Create the vector store once, then index only newly added chunks."""
        if not new_chunks:
            raise RuntimeError("No new searchable content is available.")

        chunk_ids = [
            str(chunk.metadata["chunk_id"])
            for chunk in new_chunks
        ]

        if self.vector_store is None:
            collection_name = f"insightlens-{uuid.uuid4().hex}"

            self.vector_store = Chroma.from_documents(
                documents=new_chunks,
                embedding=self.embeddings,
                collection_name=collection_name,
                ids=chunk_ids,
            )

            print(
                f"[VECTOR STORE] Created isolated collection: {collection_name}",
                flush=True,
            )
        else:
            self.vector_store.add_documents(
                documents=new_chunks,
                ids=chunk_ids,
            )

        print(
            f"[VECTOR STORE] Added chunks: {len(new_chunks)}",
            flush=True,
        )
        print(
            f"[VECTOR STORE] Total indexed chunks: {len(self.chunks)}",
            flush=True,
        )


    def _chunk_documents(
        self,
        documents: list[Document],
        source_index: int,
        source_name: str,
    ):
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=1200,
            chunk_overlap=180,
        )

        raw_chunks = splitter.split_documents(documents)
        output = []

        for index, document in enumerate(raw_chunks, start=1):
            metadata = dict(document.metadata)

            metadata["chunk_id"] = f"S{source_index}-C{index}"
            metadata["source_index"] = source_index
            metadata["source_name"] = source_name
            metadata.setdefault("source_type", "unknown")

            output.append(
                Document(
                    page_content=document.page_content,
                    metadata=metadata,
                )
            )

        return output

    def _source_record(
        self,
        name,
        source_type,
        url=None,
        video_id=None,
        transcript_status=None,
    ):
        return {
            "name": name,
            "type": source_type,
            "url": url,
            "video_id": video_id,
            "watch_url": (
                youtube_watch_url(video_id)
                if video_id
                else None
            ),
            "embed_url": (
                f"https://www.youtube-nocookie.com/embed/{video_id}"
                if video_id
                else None
            ),
            "thumbnail_url": (
                f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                if video_id
                else None
            ),
            "transcript_status": transcript_status,
        }

    def _add_documents(
        self,
        documents,
        source_name,
        source_type,
        source_url=None,
        video_id=None,
        transcript_status=None,
    ):
        if not documents:
            raise RuntimeError(
                "No readable content was found in the source."
            )

        source_index = len(self.sources) + 1
        chunks = self._chunk_documents(documents, source_index, source_name)

        if not chunks:
            raise RuntimeError(
                "The source did not produce searchable text chunks."
            )

        # Avoid leaving partially updated source state if embedding
        # or analysis fails.
        old_sources = list(self.sources)
        old_chunks = list(self.chunks)
        old_vector_store = self.vector_store

        self.sources.append(
            self._source_record(
                source_name,
                source_type,
                source_url,
                video_id,
                transcript_status,
            )
        )

        self.chunks.extend(chunks)

        try:
            self._rebuild_vector_store(chunks)
            self._generate_insights()
            self._generate_charts()
        except Exception:
            if old_vector_store is not None:
                try:
                    old_vector_store.delete(
                        ids=[
                            str(chunk.metadata["chunk_id"])
                            for chunk in chunks
                        ]
                    )
                except Exception:
                    logger.exception(
                        "Failed to roll back newly indexed chunks."
                    )

            self.sources = old_sources
            self.chunks = old_chunks
            self.vector_store = old_vector_store
            raise

        return self.result()

    def analyze_url(self, url: str):
        url = url.strip()

        if not url:
            raise RuntimeError("Please enter a URL.")

        normalized_url = (
            url
            if url.lower().startswith(("http://", "https://"))
            else f"https://{url}"
        )

        parsed = urlparse(normalized_url)

        if not parsed.netloc:
            raise RuntimeError(
                "Please enter a complete URL, including https://."
            )

        video_id = extract_video_id(normalized_url)

        if video_id:
            documents, transcript_status = get_youtube_transcript(
                normalized_url
            )

            if not documents:
                raise RuntimeError(
                    "The YouTube URL is valid, but captions could not "
                    "be retrieved. Try a video with accessible captions."
                )

            return self._add_documents(
                documents,
                documents[0].metadata.get("title", f"YouTube Video ({video_id})"),
                "youtube",
                youtube_watch_url(video_id),
                video_id,
                transcript_status,
            )

        documents = load_url_documents(normalized_url)

        return self._add_documents(
            documents,
            normalized_url,
            "web",
            normalized_url,
        )

    def analyze_pdf(self, content: bytes, filename: str):
        documents = load_pdf_documents(content, filename)

        return self._add_documents(
            documents,
            filename,
            "pdf",
        )

    def analyze_transcript(self, content: bytes, filename: str):
        documents = load_transcript_documents(content, filename)

        return self._add_documents(
            documents,
            filename,
            "transcript",
        )

    def add_transcript(self, content: bytes, filename: str):
        return self.analyze_transcript(content, filename)
    def add_url(self, url: str):
        return self.analyze_url(url)

    def add_file(self, content: bytes, filename: str):
        """Add a supported document, spreadsheet, presentation, or code file."""

        documents = load_file_documents(content, filename)

        if not documents:
            raise RuntimeError(
                f"No readable content was extracted from {filename}."
        )

        source_type = documents[0].metadata.get(
        "source_type",
        "document",
    )

        return self._add_documents(
        documents,
        filename,
        source_type,
    )
    def _evidence_text(self, documents: list[Document]) -> str:
        blocks = []

        for index, doc in enumerate(documents, start=1):
            metadata = doc.metadata
            source = metadata.get("source", "Unknown source")

            location = (
                metadata.get("timestamp")
                or metadata.get("page")
            )

            location_text = (
                f" | Location: {location}"
                if location is not None
                else ""
            )

            blocks.append(
                f"[E{index}] Source: {source}{location_text}\n"
                f"{doc.page_content[:1800]}"
            )

        return "\n\n".join(blocks)

    @staticmethod
    def _parse_json(text: str):
        """Parse a JSON object, including one wrapped in Markdown fences."""
        if not isinstance(text, str) or not text.strip():
            return None

        cleaned = text.strip()

        cleaned = re.sub(
            r"^\s*```(?:json)?\s*",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\s*```\s*$", "", cleaned)

        try:
            result = json.loads(cleaned)
            return result if isinstance(result, dict) else None
        except json.JSONDecodeError:
            pass

        # Recover a JSON object surrounded by explanatory text.
        decoder = json.JSONDecoder()
        start = cleaned.find("{")

        while start != -1:
            try:
                result, _ = decoder.raw_decode(cleaned[start:])
                if isinstance(result, dict):
                    return result
            except json.JSONDecodeError:
                pass

            start = cleaned.find("{", start + 1)

        return None

    @staticmethod
    def _response_text(response):
        """Extract textual content from a model response safely."""
        content = getattr(response, "content", response)

        if isinstance(content, str):
            return content

        if isinstance(content, list):
            text_parts = []

            for part in content:
                if isinstance(part, str):
                    text_parts.append(part)
                elif isinstance(part, dict):
                    text_value = part.get("text")
                    if isinstance(text_value, str):
                        text_parts.append(text_value)

            return "\n".join(text_parts)

        if isinstance(content, dict):
            return json.dumps(content, ensure_ascii=False)

        return str(content) if content is not None else ""

    def _generate_insights(self):
        """Generate a structured analysis and retry once if JSON is invalid."""
        # Select representative chunks across the complete document.
        total_chunks = len(self.chunks)
        sample_size = min(12, total_chunks)

        if sample_size == 1:
            selected_indexes = [0]
        elif sample_size > 1:
            selected_indexes = [
        round(index * (total_chunks - 1) / (sample_size - 1))
        for index in range(sample_size)
    ]
        else:
            selected_indexes = []

        evidence_docs = [self.chunks[index] for index in selected_indexes]

    # Keep evidence IDs aligned with the actual evidence sent to the model.
        evidence = self._evidence_text(evidence_docs)
        while evidence_docs and len(evidence) > 8500:
            evidence_docs = evidence_docs[:-1]
            evidence = self._evidence_text(evidence_docs)

        if not evidence.strip():
            raise RuntimeError("No readable evidence is available for analysis."
    )

        schema = """{
  "summary": "Two to four concise paragraphs.",
  "key_points": [
    {"text": "A supported point", "evidence": ["E1"]}
  ],
  "findings": [
    {
      "text": "A supported finding",
      "evidence": ["E1"],
      "confidence": 0.8
    }
  ],
  "concepts": [
    {"text": "A supported concept", "evidence": ["E1"]}
  ]
}"""

        prompt = f"""
You are the InsightLens research analysis engine.

Use ONLY the supplied evidence. Never invent facts.

Return exactly one valid JSON object matching this schema:
{schema}

Requirements:

Requirements:
- Return JSON only. No Markdown fences or commentary.
- Use double quotes for all keys and string values.
- Escape special characters correctly.
- Do not use trailing commas.
- Each category must be an array.
- Every evidence ID must match an ID in the supplied evidence.
- Each evidence excerpt must directly support the specific claim it is attached to.
- Do not cite an excerpt merely because it discusses the same general topic.
- If no supplied excerpt directly supports a claim, omit that claim.
- Use only evidence IDs that identify the relevant supporting passage.
- Confidence must be a number between 0 and 1.
- Keep key points, findings, and concepts concise.
- If evidence is insufficient, use an empty array.
- Do not invent statistics, trends, or conclusions.
- Do not describe charts unless the evidence supports them.


EVIDENCE:
{evidence}
"""

        response = self.llm.invoke(prompt)
        raw = self._response_text(response)
        data = self._parse_json(raw)

        if not isinstance(data, dict):
            logger.warning(
                "Analysis response was not valid JSON; retrying once. "
                "Response length=%d, finish_reason=%s",
                len(raw),
                getattr(response, "response_metadata", {}).get(
                    "finish_reason", "unknown"
                ),
            )

            retry_prompt = f"""
Your previous answer was not a valid JSON object.

Return ONLY one complete, valid JSON object matching this schema:
{schema}

Use only the evidence below.
Do not include Markdown fences, commentary, or text outside the JSON.
Use empty arrays when evidence is insufficient.
Every evidence ID must be valid.
Confidence must be a number between 0 and 1.
Do not invent facts.

EVIDENCE:
{evidence[:6000]}
"""

            response = self.llm.invoke(retry_prompt)
            raw = self._response_text(response)
            data = self._parse_json(raw)

        if not isinstance(data, dict):
            finish_reason = getattr(
                response, "response_metadata", {}
            ).get("finish_reason", "unknown")

            logger.error(
                "Analysis JSON parsing failed after retry. "
                "Response length=%d, finish_reason=%s, response_preview=%r",
                len(raw),
                finish_reason,
                raw[:500],
            )

            raise RuntimeError(
                "The AI could not return valid JSON after two attempts. "
                "Please retry. If the issue continues, check the backend "
                "logs and verify the configured Groq model."
            )

        # Normalize the fields so the frontend always receives
        # predictable data types.
        summary = data.get("summary", "")
        self.summary = (
            summary.strip() if isinstance(summary, str) else ""
        )

        self.key_points = self._normalise_items(
            data.get("key_points")
        )

        self.findings = self._normalise_items(
            data.get("findings"),
            include_confidence=True,
        )

        self.concepts = self._normalise_items(
            data.get("concepts")
        )

        # Validate evidence IDs against the evidence supplied to the model.
        valid_ids = {
            f"E{index}"
            for index in range(1, len(evidence_docs) + 1)
        }

        for item in (
            self.key_points + self.findings + self.concepts
        ):
            claim = item.get("text","")
            supporting_docs = self._find_supporting_evidence(claim, limit=3)
            item["evidence"] = []
            item["evidence_details"] = []
            if not supporting_docs:
                continue
             # Create evidence IDs that map directly to these retrieved documents.
            for index, document in enumerate(supporting_docs, start=1):
                evidence_id = f"E{index}"
                metadata = document.metadata

                item["evidence"].append(evidence_id)
                item["evidence_details"].append({
                    "id": evidence_id,
                    "source": metadata.get("source", "Unknown source"),
                    "source_type": metadata.get("source_type"),
                    "page": metadata.get("page"),
                    "timestamp": metadata.get("timestamp"),
                    "timestamp_url": metadata.get("timestamp_url"),
                    "excerpt": document.page_content[:420].strip(),
                })

    @staticmethod
    def _normalise_items(items, include_confidence=False):
        result = []

        if not isinstance(items, list):
            return result

        for item in items:
            if isinstance(item, str):
                result.append({
                    "text": item.strip(),
                    "evidence": [],
                    "confidence": None,
                })
                continue

            if not isinstance(item, dict) or not item.get("text"):
                continue

            evidence = item.get("evidence", [])

            if not isinstance(evidence, list):
                evidence = []

            confidence = (
                item.get("confidence")
                if include_confidence
                else None
            )

            try:
                confidence = (
                    max(0.0, min(1.0, float(confidence)))
                    if confidence is not None
                    else None
                )
            except (TypeError, ValueError):
                confidence = None

            result.append({
                "text": str(item["text"]).strip(),
                "evidence": [
                    str(value)
                    for value in evidence
                    if re.fullmatch(r"E\d+", str(value))
                ],
                "confidence": confidence,
            })

        return result

    def _generate_charts(self):
        """
        Detect explicit year/value pairs only.

        Examples:
            2021: 20
            2022 - $28M
            2023 | 41%

        At least three unique data points are required.
        """
        text = "\n".join(
            doc.page_content
            for doc in self.chunks
        )

        pattern = (
            r"\b((?:19|20)\d{2})\b\s*"
            r"(?::|\||-)\s*"
            r"([$â‚¬Â£â‚¹]?\s*\d+(?:[,.]\d+)?\s*[KMBkmb%]?)"
        )

        matches = re.findall(pattern, text)

        points = []
        seen = set()

        for year, raw_value in matches:
            value_text = raw_value.replace(",", "").strip()

            numeric = re.search(
                r"\d+(?:\.\d+)?",
                value_text,
            )

            if not numeric:
                continue

            value = float(numeric.group(0))
            suffix = value_text[-1:].upper()

            if suffix == "K":
                value *= 1_000
            elif suffix == "M":
                value *= 1_000_000
            elif suffix == "B":
                value *= 1_000_000_000

            key = (year, value)

            if key in seen:
                continue

            seen.add(key)
            points.append({
                "label": year,
                "value": value,
            })

        if len(points) < 3:
            self.charts = []
            return

        self.charts = [{
            "type": "line",
            "title": "Detected trend",
            "x_label": "Year",
            "y_label": "Value",
            "data": points[:12],
            "source": (
                self.sources[0]["name"]
                if self.sources
                else "Source"
            ),
            "automatic": True,
        }]
    def _find_supporting_evidence(self, claim, limit = 3):
        """Retrieve document chunks relevant to a specific claim"""
        if not isinstance(claim, str) or not claim.strip():
            return []
        if self.vector_store is None:
            return []
        try:
            documents = self.vector_store.similarity_search(
                claim.strip(), k=limit,)
        except Exception:
            logger.exception("Failed to retrieve evidence for claim %s",
                             claim[:150],)
            return []
        results = []
        seen = set()
        for document in documents:
            excerpt = document.page_content.strip()
            if not excerpt or excerpt in seen:
                continue
            seen.add(excerpt)
            results.append(document)
        return results
    def _evidence_lookup(self, evidence_ids, documents=None):
        if documents is None:
            documents = self.chunks[:30]
        lookup = {}

        for index, doc in enumerate(documents, start=1):
            lookup[f"E{index}"] = doc

        result = []

        for evidence_id in evidence_ids or []:
            doc = lookup.get(evidence_id)

            if doc is None:
                continue

            metadata = doc.metadata

            result.append({
                "id": evidence_id,
                "source": metadata.get(
                    "source",
                    "Unknown source",
                ),
                "source_type": metadata.get("source_type"),
                "page": metadata.get("page"),
                "timestamp": metadata.get("timestamp"),
                "timestamp_url": metadata.get("timestamp_url"),
                "excerpt": doc.page_content[:420].strip(),
            })

        return result

    def result(self):
        return {
            "source": self.primary_source,
            "sources": self.sources,
            "summary": self.summary,
            "key_points": self.key_points,
            "findings": self.findings,
            "concepts": self.concepts,
            "charts": self.charts,
            "chunk_count": len(self.chunks),
        }


    def translate_result(self, language: str = "English"):
        """Translate insight text while preserving original evidence metadata."""

        allowed_languages = {
            "English", "Telugu", "Hindi", "Tamil", "Kannada",
            "Malayalam", "Spanish", "French", "German",
        }

        language = language.strip()

        if language not in allowed_languages:
            raise RuntimeError("Please select a supported language.")

        original = {
            "summary": self.summary,
            "key_points": self.key_points,
            "findings": self.findings,
            "concepts": self.concepts,
        }

        if language == "English":
            return original

        def translate_text(text):
            if not isinstance(text, str) or not text.strip():
                return text

            prompt = f"""
Translate the following research insight into {language}.

Rules:
- Translate the meaning accurately and naturally.
  - Do not add explanations or new facts.
- Keep technical terms and proper nouns recognizable.
- Return only the translated text, without quotes or Markdown.

Text:
{text}
"""
            response = self.llm.invoke(prompt)
            translated_text = self._response_text(response).strip()

            if not translated_text:
                raise RuntimeError(
                    "Translation returned empty text. Please retry."
                )

            return translated_text

        result = {"summary": translate_text(original["summary"])}

        for field in ("key_points", "findings", "concepts"):
            translated_items = []

            for original_item in original[field]:
                safe_item = dict(original_item)
                safe_item["text"] = translate_text(
                    original_item.get("text", "")
                )
                translated_items.append(safe_item)

            result[field] = translated_items

        return result


    @staticmethod
    def _should_search_web(question: str) -> bool:
        """Search the web when a question needs current or external information."""
        web_triggers = (
            r"\blatest\b",
            r"\bcurrent\b",
            r"\btoday\b",
            r"\brecent\b",
            r"\bnews\b",
            r"\bthis year\b",
            r"\bas of \d{4}\b",
            r"\b202[5-9]\b",
            r"\bprice\b",
            r"\bpricing\b",
            r"\brelease\b",
            r"\bversion\b",
            r"\bofficial documentation\b",
            r"\breferences\b",
            r"\bsources\b",
            r"\bsearch the web\b",
            r"\bonline\b",
        )

        return any(
            re.search(pattern, question, re.IGNORECASE)
            for pattern in web_triggers
        )

    def _search_web(self, question: str) -> list:
        """Retrieve a small set of web results. Never let search failure break learning."""
        api_key = os.getenv("TAVILY_API_KEY", "").strip()

        if not api_key:
            logger.warning("Tavily search skipped: API key is not configured.")
            return []

        try:
            from tavily import TavilyClient

            client = TavilyClient(api_key=api_key)
            response = client.search(
                query=question[:500],
                search_depth="basic",
                max_results=4,
                include_answer=False,
            )

            sources = []

            for item in response.get("results", []):
                title = str(item.get("title") or "Web source").strip()
                url = str(item.get("url") or "").strip()
                content = str(item.get("content") or "").strip()

                if not url.startswith(("https://", "http://")) or not content:
                    continue

                sources.append({
                    "title": title[:250],
                    "url": url,
                    "content": content[:1500],
                })

            return sources

        except Exception:
            logger.exception("Tavily web search failed; continuing without web results.")
            return []

    def generate_study_tool(self, tool: str, language: str = "English"):
        """Generate source-grounded study material from indexed chunks."""
        if tool not in {"notes", "flashcards", "diagram"}:
            raise RuntimeError("Unsupported study tool.")
        if not self.chunks:
            raise RuntimeError("Analyze a source before generating study materials.")

        total = len(self.chunks)
        count = min(12, total)
        indexes = [
            round(i * (total - 1) / max(count - 1, 1))
            for i in range(count)
        ]
        docs = [self.chunks[i] for i in indexes]
        context = self._evidence_text(docs)

        instructions = {
            "notes": (
                'Return JSON: {"content":"Markdown study notes"}. '
                "Create detailed, organized notes with headings, definitions, "
                "relationships, supported examples and recap."
            ),
            "flashcards": (
                'Return JSON: {"cards":[{"question":"...","answer":"..."}]}. '
                "Create 12-20 informative cards across the source."
            ),
            "diagram": (
                'Return JSON: {"mermaid":"...","description":"..."}. '
                "Use Mermaid flowchart TD syntax, mapping source-supported "
                "processes or concept relationships. No fences."
            ),
        }

        def validate(data):
            if not isinstance(data, dict):
                return False

            if tool == "notes":
                return isinstance(data.get("content"), str) and bool(
                    data["content"].strip()
                )

            if tool == "flashcards":
                cards = data.get("cards")
                return (
                    isinstance(cards, list)
                    and len(cards) > 0
                    and all(
                        isinstance(card, dict)
                        and isinstance(card.get("question"), str)
                        and bool(card["question"].strip())
                        and isinstance(card.get("answer"), str)
                        and bool(card["answer"].strip())
                        for card in cards
                    )
                )

            if tool == "diagram":
                return (
                    isinstance(data.get("mermaid"), str)
                    and bool(data["mermaid"].strip())
                )

            return False

        prompt = f"""Generate study material grounded strictly in the evidence.
Write in {language}. Do not invent details.
{instructions[tool]}
Evidence:
{context}
Return valid JSON only."""

        for attempt in range(2):
            current_prompt = prompt

            if attempt == 1:
                current_prompt += (
                    "\nYour previous response was not valid for the requested "
                    "format. Correct it and return a complete valid JSON object "
                    "with the required fields. Do not use Markdown fences."
                )

            try:
                response = self.llm.invoke(current_prompt)
                response_text = self._response_text(response)
                parsed = self._parse_json(response_text)

                if validate(parsed):
                    return parsed

                logger.warning(
                    "Study material validation failed for tool=%s, attempt=%s.",
                    tool,
                    attempt + 1,
                )

            except Exception:
                logger.exception(
                    "Study material generation failed for tool=%s, attempt=%s.",
                    tool,
                    attempt + 1,
                )

        raise RuntimeError(
            "The AI could not generate valid study material. "
            "Please try again."
        )

    def ask(self, question: str, language: str = "English", learning_mode: str | None = None, level: str = "Beginner",):

        cleaned_question = question.strip()

        if not cleaned_question:
            raise RuntimeError("Please enter a question.")

        allowed_languages = {
        "English", "Telugu", "Hindi", "Tamil", "Kannada",
        "Malayalam", "Spanish", "French", "German",
    }

        if language not in allowed_languages:
            raise RuntimeError("Please select a supported language.")
        allowed_learning_modes = {
            "explain",
            "simplify",
            "step_by_step",
            "example",
            "explain_code",
        }

        allowed_levels = {
            "Beginner",
            "Intermediate",
            "Advanced",
        }

        if learning_mode is not None:
            if learning_mode not in allowed_learning_modes:
                raise RuntimeError("Please select a supported learning mode.")

            if level not in allowed_levels:
                raise RuntimeError("Please select a supported learning level.")

        learning_instructions = {
            "explain": (
                "Explain the concept clearly, define important terms, "
                "and show how the ideas connect."
            ),
            "simplify": (
                "Simplify the difficult material into smaller, easy-to-understand "
                "parts. Explain unfamiliar terminology."
            ),
            "step_by_step": (
                "Teach the topic in a logical sequence. Number the steps "
                "and explain each step clearly."
            ),
            "example": (
                "Teach the concept using a practical example supported by "
                "the supplied evidence. Do not invent source-specific facts."
            ),
            "explain_code": (
                "Explain the code found in the supplied evidence, including "
                "its purpose, important statements, logic, and output where "
                "the evidence supports it. If no relevant code is available, "
                "say so clearly."
            ),
        }

        teaching_instruction = ""

        if learning_mode is not None:
            teaching_instruction = (
                f"Teaching approach: {learning_instructions[learning_mode]}\n"
                f"Student level: {level}.\n"
                "Adjust vocabulary, depth, and explanations to this level. "
                "For Beginner, assume no prior knowledge. For Intermediate, "
                "explain the underlying logic. For Advanced, include deeper "
                "technical details where supported by the evidence.\n"
                "Use headings and short sections where they improve clarity."
            )

    # Retrieve more candidates so useful evidence is less likely to be missed.
        retrieved_docs = self.vector_store.similarity_search(
            cleaned_question,
            k=8,
        )
        # Allow only sources belonging to the current engine.
        valid_source_indices = set(
        range(1, len(self.sources) + 1))

        retrieved_docs = [
            doc
            for doc in retrieved_docs
            if doc.metadata.get("source_index") in valid_source_indices
        ]
        print("\n[QA RETRIEVAL DEBUG]", flush=True)
        print(f"Question: {cleaned_question}", flush=True)
        print(f"Source records: {self.sources}", flush=True)
        valid_source_names = {
        str(source.get("name", "")).strip().lower()
        for source in self.sources
         if source.get("name")
        }
        docs_from_valid_sources = []
        for index, doc in enumerate(retrieved_docs, start=1):
            metadata = doc.metadata
            retrieved_source = str(metadata.get("source_name") or metadata.get("source") or "").strip().lower()
            print(
        f"Chunk {index}: "
        f"source={doc.metadata.get('source')}, "
        f"source_index={doc.metadata.get('source_index')}, "
        f"video_id={doc.metadata.get('video_id')}, "
        f"text={doc.page_content[:180]!r}",
        flush=True,
    )
        if retrieved_source in valid_source_names:
            docs_from_valid_sources.append(doc)
        else:
            print(
                f"[QA WARNING] Rejected document form"
                f"unexpected source: {retrieved_source}",
                flush=True,
            )
        retrieved_docs = docs_from_valid_sources
        if not retrieved_docs:
            raise RuntimeError(
                "No relevant source content was retrieved."
            )

    # Remove exact duplicate chunks while keeping retrieval order.
        docs = []
        seen_content = set()

        for doc in retrieved_docs:
            normalized_content = " ".join(doc.page_content.split())

            if not normalized_content or normalized_content in seen_content:
                continue

            seen_content.add(normalized_content)
            docs.append(doc)

            if len(docs) == 6:
                break

        if not docs:
            raise RuntimeError(
            "No readable source content was retrieved."
        )

        context = self._evidence_text(docs)

        prompt = f"""
You are a careful research assistant and  and educational tutor.

Answer the user's question using ONLY the supplied evidence.
Write your complete answer in {language}.
{teaching_instruction}
Rules:
1. Do not invent facts or use outside knowledge.
2. Cite supporting statements using [E1], [E2], etc.
3. Use only evidence IDs that appear in the supplied context.
4. Keep evidence IDs exactly as written, even when answering
   in another language.
5. If the evidence does not answer the question, clearly say
   in {language} that the information is not available in
   the analyzed sources.
6. Distinguish explicit facts from reasonable interpretations.
7. Be clear and concise. Do not claim that a source proves
   something it does not actually support.

EVIDENCE:
{context}

QUESTION:
{cleaned_question}

Answer in {language}:
"""

        answer = self.llm.invoke(prompt).content.strip()

        if not answer:
            raise RuntimeError("The model returned an empty answer.")

    # Keep only references that correspond to retrieved documents.
        evidence = []

        for index, doc in enumerate(docs, start=1):
            evidence_id = f"E{index}"

            if f"[{evidence_id}]" not in answer:
                continue

            metadata = doc.metadata

            evidence.append({
            "id": evidence_id,
            "source": metadata.get("source", "Unknown source"),
            "page": metadata.get("page"),
            "timestamp": metadata.get("timestamp"),
            "timestamp_url": metadata.get("timestamp_url"),
            "excerpt": doc.page_content[:420].strip(),
        })

        history_item = {
        "question": cleaned_question,
        "answer": answer,
        "evidence": evidence,
    }

        self.qa_history.append(history_item)

        return history_item

    def compare(self):
        if len(self.sources) < 2:
            raise RuntimeError(
                "Add at least two sources before comparing them."
            )

        evidence = self._evidence_text(self.chunks[:40])

        source_names = "\n".join(
            f"S{index + 1}: {source['name']}"
            for index, source in enumerate(self.sources)
        )

        prompt = f"""
Compare the following sources using only the supplied evidence.

Return one valid JSON object, without Markdown fences:
{{
  "overview": "...",
  "agreements": ["..."],
  "differences": ["..."],
  "source_positions": [
    {{"source": "S1", "summary": "..."}}
  ],
  "missing_information": ["..."]
}}

Every statement must be supported by the evidence.
Do not invent claims. Keep the result concise.

SOURCES:
{source_names}

EVIDENCE:
{evidence}
"""

        response = self.llm.invoke(prompt)
        data = self._parse_json(response.content)

        if not isinstance(data, dict):
            raise RuntimeError(
                "The comparison response was not valid JSON. "
                "Please retry the comparison."
            )

        self.comparison = data
        return data

    def export_pdf(self) -> bytes:
        """Export the current research results as a formatted PDF."""
        buffer = io.BytesIO()

        document = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            rightMargin=18 * mm,
            leftMargin=18 * mm,
            topMargin=22 * mm,
            bottomMargin=20 * mm,
            title="InsightLens Research Report",
            author="InsightLens",
        )

        charcoal = colors.HexColor("#20242C")
        orange = colors.HexColor("#F28C28")
        muted = colors.HexColor("#626B78")
        light_grey = colors.HexColor("#F2F4F7")
        border_grey = colors.HexColor("#D8DDE5")

        styles = getSampleStyleSheet()

        styles.add(ParagraphStyle(
            name="ILTitle",
            parent=styles["Title"],
            fontName="Helvetica-Bold",
            fontSize=23,
            leading=29,
            alignment=TA_LEFT,
            textColor=charcoal,
            spaceAfter=7,
        ))

        styles.add(ParagraphStyle(
            name="ILSubtitle",
            parent=styles["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=13,
            textColor=muted,
            spaceAfter=12,
        ))

        styles.add(ParagraphStyle(
            name="ILSection",
            parent=styles["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=13,
            leading=17,
            textColor=charcoal,
            spaceBefore=13,
            spaceAfter=7,
            keepWithNext=True,
        ))

        styles.add(ParagraphStyle(
            name="ILBody",
            parent=styles["BodyText"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=14,
            textColor=charcoal,
            spaceAfter=7,
            wordWrap="LTR",
        ))

        styles.add(ParagraphStyle(
            name="ILSmall",
            parent=styles["BodyText"],
            fontName="Helvetica",
            fontSize=8,
            leading=11,
            textColor=muted,
            spaceAfter=4,
            wordWrap="LTR",
        ))

        styles.add(ParagraphStyle(
            name="ILTableHeader",
            parent=styles["BodyText"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=colors.white,
        ))

        styles.add(ParagraphStyle(
            name="ILTableCell",
            parent=styles["BodyText"],
            fontName="Helvetica",
            fontSize=8,
            leading=11,
            textColor=charcoal,
            wordWrap="LTR",
        ))

        def safe_text(value):
            return escape(self._clean_report_text(value))

        def paragraph(value, style="ILBody"):
            return Paragraph(safe_text(value), styles[style])

        def add_section(story, heading):
            story.append(Spacer(1, 4))
            story.append(
                Paragraph(
                    safe_text(heading),
                    styles["ILSection"],
                )
            )
            story.append(HRFlowable(
                width="100%",
                thickness=1.2,
                color=orange,
                spaceAfter=8,
            ))

        def add_bullets(story, items):
            if not items:
                story.append(
                    paragraph("No items available.", "ILSmall")
                )
                return

            for item in items:
                if isinstance(item, str):
                    text = item
                    evidence_ids = []
                    confidence = None
                elif isinstance(item, dict):
                    text = item.get("text", "")
                    evidence_ids = item.get("evidence", []) or []
                    confidence = item.get("confidence")
                else:
                    continue

                cleaned = self._clean_report_text(text)

                if not cleaned:
                    continue

                details = []

                if confidence is not None:
                    try:
                        details.append(
                            f"Confidence: "
                            f"{round(float(confidence) * 100)}%"
                        )
                    except (TypeError, ValueError):
                        pass

                if evidence_ids:
                    details.append(
                        "Evidence: " + ", ".join(
                            str(value) for value in evidence_ids
                        )
                    )

                story.append(KeepTogether([
                    paragraph("â€¢ " + cleaned),
                    paragraph(
                        " | ".join(details),
                        "ILSmall",
                    ) if details else Spacer(1, 2),
                ]))

        story = []

        story.append(
            Paragraph(
                "InsightLens",
                styles["ILTitle"],
            )
        )

        story.append(
            Paragraph(
                "RESEARCH REPORT  |  AI-ASSISTED SOURCE ANALYSIS",
                styles["ILSubtitle"],
            )
        )

        story.append(HRFlowable(
            width="100%",
            thickness=2,
            color=orange,
            spaceAfter=12,
        ))

        # Source overview.
        add_section(story, "Source Overview")

        story.append(
            paragraph(f"Sources analyzed: {len(self.sources)}")
        )
        story.append(
            paragraph(f"Searchable text chunks: {len(self.chunks)}")
        )

        source_rows = [[
            Paragraph("TYPE", styles["ILTableHeader"]),
            Paragraph("SOURCE", styles["ILTableHeader"]),
            Paragraph("DETAIL", styles["ILTableHeader"]),
        ]]

        for source in self.sources:
            source_type = safe_text(
                source.get("type", "Unknown").upper()
            )
            source_name = safe_text(
                source.get("name", "Unnamed source")
            )
            source_url = safe_text(source.get("url") or "â€”")

            source_rows.append([
                Paragraph(source_type, styles["ILTableCell"]),
                Paragraph(source_name, styles["ILTableCell"]),
                Paragraph(source_url, styles["ILTableCell"]),
            ])

        if len(source_rows) > 1:
            source_table = Table(
                source_rows,
                colWidths=[25 * mm, 58 * mm, 79 * mm],
                repeatRows=1,
                hAlign="LEFT",
            )

            source_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), charcoal),
                ("GRID", (0, 0), (-1, -1), 0.35, border_grey),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                    colors.white,
                    light_grey,
                ]),
            ]))

            story.append(source_table)

        # Summary.
        add_section(story, "Executive Summary")

        if self.summary.strip():
            for block in re.split(r"\n\s*\n", self.summary.strip()):
                if block.strip():
                    story.append(paragraph(block))
        else:
            story.append(
                paragraph("No summary is available.", "ILSmall")
            )

        # Key points, findings and concepts.
        add_section(story, "Key Points")
        add_bullets(story, self.key_points)

        add_section(story, "Main Findings")
        add_bullets(story, self.findings)

        add_section(story, "Important Concepts")
        add_bullets(story, self.concepts)

        # Only display charts generated from explicit data.
        if self.charts:
            add_section(story, "Detected Data")

            for chart in self.charts:
                story.append(
                    paragraph(
                        chart.get("title", "Data table"),
                    )
                )

                chart_data = chart.get("data", [])

                rows = [[
                    Paragraph("LABEL", styles["ILTableHeader"]),
                    Paragraph("VALUE", styles["ILTableHeader"]),
                ]]

                for point in chart_data:
                    rows.append([
                        Paragraph(
                            safe_text(point.get("label", "")),
                            styles["ILTableCell"],
                        ),
                        Paragraph(
                            safe_text(point.get("value", "")),
                            styles["ILTableCell"],
                        ),
                    ])

                if len(rows) > 1:
                    chart_table = Table(
                        rows,
                        colWidths=[65 * mm, 45 * mm],
                        repeatRows=1,
                    )

                    chart_table.setStyle(TableStyle([
                        ("BACKGROUND", (0, 0), (-1, 0), charcoal),
                        ("GRID", (0, 0), (-1, -1), 0.35, border_grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 6),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                        ("TOPPADDING", (0, 0), (-1, -1), 6),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [
                            colors.white,
                            light_grey,
                        ]),
                    ]))

                    story.append(chart_table)
                    story.append(Spacer(1, 8))

        # Question-answer history.
        if self.qa_history:
            add_section(story, "Questions and Answers")

            for item in self.qa_history:
                question = self._clean_report_text(
                    item.get("question", "")
                )
                answer = self._clean_report_text(
                    item.get("answer", "")
                )

                story.append(KeepTogether([
                    paragraph("Question: " + question),
                    paragraph("Answer: " + answer),
                ]))

                evidence = item.get("evidence", [])

                if evidence:
                    story.append(
                        paragraph(
                            "Supporting evidence: "
                            + ", ".join(
                                str(entry.get("id", ""))
                                for entry in evidence
                            ),
                            "ILSmall",
                        )
                    )

                story.append(Spacer(1, 5))

        # Source comparison, when requested.
        if isinstance(self.comparison, dict):
            add_section(story, "Source Comparison")

            overview = self.comparison.get("overview", "")
            if overview:
                story.append(paragraph(overview))

            for key, title in (
                ("agreements", "Agreements"),
                ("differences", "Differences"),
                ("missing_information", "Missing Information"),
            ):
                values = self.comparison.get(key, [])
                if values:
                    story.append(
                        Paragraph(
                            safe_text(title),
                            styles["Heading3"],
                        )
                    )
                    add_bullets(story, values)

            positions = self.comparison.get("source_positions", [])
            if positions:
                story.append(
                    Paragraph(
                        "Source Positions",
                        styles["Heading3"],
                    )
                )
                add_bullets(
                    story,
                    [
                        {
                            "text": (
                                str(entry.get("source", "Source"))
                                + ": "
                                + str(entry.get("summary", ""))
                            )
                        }
                        for entry in positions
                        if isinstance(entry, dict)
                    ],
                )

        def draw_page(canvas, doc):
            canvas.saveState()

            width, height = A4

            canvas.setStrokeColor(orange)
            canvas.setLineWidth(2)
            canvas.line(
                doc.leftMargin,
                height - 12 * mm,
                width - doc.rightMargin,
                height - 12 * mm,
            )

            canvas.setFont("Helvetica", 8)
            canvas.setFillColor(muted)

            canvas.drawString(
                doc.leftMargin,
                10 * mm,
                "InsightLens | Research Report",
            )

            canvas.drawRightString(
                width - doc.rightMargin,
                10 * mm,
                f"Page {doc.page}",
            )

            canvas.restoreState()

        document.build(
            story,
            onFirstPage=draw_page,
            onLaterPages=draw_page,
        )

        return buffer.getvalue()
