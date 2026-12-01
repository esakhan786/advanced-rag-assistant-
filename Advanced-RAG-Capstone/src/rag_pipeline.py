"""
The Advanced RAG pipeline: every step, in order, in one readable file.

    User question
        -> multi-query generation      (src/retrieval.py)
        -> hybrid retrieval            (src/retrieval.py)
        -> parent context recovery     (src/retrieval.py)
        -> cross-encoder reranking     (src/reranking.py)
        -> context refinement          (src/refinement.py)
        -> Gemini answer + sources     (this file)

Each step lives in its own module so you can read it on its own, and
`answer_question()` below glues them together so you can see the whole
architecture at a glance.
"""

import logging
import time
from typing import Dict, Generator, List

import config
from langchain_core.chat_history import InMemoryChatMessageHistory
from langchain_core.documents import Document
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from llm_client import get_chat_model
from src.chunking import build_parent_lookup
from src.indexing import load_doc_store, load_vector_store
from src.memory import format_history, get_recent_messages
from src.refinement import describe_source, refine_context
from src.reranking import rerank_documents
from src.retrieval import (
    build_keyword_retriever,
    generate_query_variants,
    hybrid_retrieve,
    recover_parents,
)

logger = logging.getLogger(__name__)


# The instructions that keep the model honest. "Only use the context" is the
# single most important line in any RAG prompt: it is what stops the model
# from answering from its own general knowledge.
ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a helpful assistant answering questions about internal "
            "company documents.\n\n"
            "Rules:\n"
            "- Answer ONLY using the context below.\n"
            "- If the context does not contain the answer, say so plainly "
            "instead of guessing.\n"
            "- Mention the source numbers you used, like [1] or [2].\n"
            "- Keep the answer clear and concise.\n\n"
            "Context:\n{context}",
        ),
        MessagesPlaceholder("history"),
        ("human", "{question}"),
    ]
)


def load_pipeline() -> Dict[str, object]:
    """
    Load everything the pipeline needs to answer questions.

    Opening the vector store, reading the chunks from disk and building the
    BM25 index takes a moment, so we do it once and let the Streamlit app
    keep the result in `st.session_state`.

    Returns:
        A dictionary with three keys:
            "vector_store"      - FAISS or Pinecone, for semantic search.
            "keyword_retriever" - BM25, for exact word matching.
            "parent_lookup"     - parent_id -> parent Document.

    Raises:
        FileNotFoundError: If the index has not been built yet.
    """
    parents, children = load_doc_store()
    if not children:
        raise FileNotFoundError(
            "No indexed documents found. Build the vector database first."
        )

    return {
        "vector_store": load_vector_store(),
        "keyword_retriever": build_keyword_retriever(children),
        "parent_lookup": build_parent_lookup(parents),
    }


def retrieve_for_question(
    question: str,
    pipeline: Dict[str, object],
    memory: InMemoryChatMessageHistory,
    enable_multi_query: bool | None = None,
) -> Dict[str, object]:
    """
    Run every pipeline step EXCEPT the final LLM answer generation.

    Splitting retrieval from generation lets the Streamlit UI show a spinner
    only during the fast CPU-bound steps (retrieval, reranking), and then
    stream the Gemini response token-by-token so the user sees words appearing
    immediately instead of a 10-30 second blank screen.

    Args:
        question: What the user typed.
        pipeline: The objects returned by `load_pipeline()`.
        memory: The conversation history for this session.

    Returns:
        A dictionary with:
            "queries"          - expanded query variants.
            "selected"         - final context documents.
            "context_text"     - formatted context string, ready for the LLM.
            "debug"            - intermediate results for the debug panel.
            "timings"          - wall-clock seconds per stage.
            "no_results"       - True if no candidates were found.

    Raises:
        ValueError: If the question is empty.
    """
    if not question or not question.strip():
        raise ValueError("Please type a question first.")

    timings: Dict[str, float] = {}
    t_total = time.perf_counter()

    # Step 1: Query expansion (Gemini call #1, optional, time-limited)
    t0 = time.perf_counter()
    history_text = format_history(memory)
    queries = generate_query_variants(
        question, history_text, enable_multi_query=enable_multi_query
    )
    timings["query_expansion_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 1 query expansion: %.2fs -> %d queries",
        timings["query_expansion_s"],
        len(queries),
    )

    # Step 2: Hybrid retrieval (parallel)
    t0 = time.perf_counter()
    candidate_children = hybrid_retrieve(
        queries,
        pipeline["vector_store"],
        pipeline["keyword_retriever"],
    )
    timings["hybrid_retrieve_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 2 hybrid retrieve: %.2fs -> %d child chunks",
        timings["hybrid_retrieve_s"],
        len(candidate_children),
    )

    if not candidate_children:
        timings["total_retrieval_s"] = round(time.perf_counter() - t_total, 3)
        return {
            "queries": queries,
            "selected": [],
            "context_text": "",
            "debug": {
                "original_query": question,
                "generated_queries": queries,
                "retrieved": [],
                "reranked": [],
                "final_context": [],
            },
            "timings": timings,
            "no_results": True,
        }

    # Step 3: Recover parent chunks
    t0 = time.perf_counter()
    candidate_parents = recover_parents(candidate_children, pipeline["parent_lookup"])
    timings["recover_parents_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 3 recover parents: %.2fs -> %d parent chunks",
        timings["recover_parents_s"],
        len(candidate_parents),
    )

    # Step 4: Cross-encoder reranking (CPU, local model)
    t0 = time.perf_counter()
    reranked = rerank_documents(question, candidate_parents)
    timings["rerank_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 4 rerank: %.2fs -> %d chunks kept",
        timings["rerank_s"],
        len(reranked),
    )

    # Step 5: Context refinement
    t0 = time.perf_counter()
    selected, context_text = refine_context(reranked)
    timings["refine_context_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 5 context refinement: %.2fs -> %d chunks, %d chars",
        timings["refine_context_s"],
        len(selected),
        len(context_text),
    )

    timings["total_retrieval_s"] = round(time.perf_counter() - t_total, 3)

    logger.info(
        "[pipeline] Retrieval complete in %.2fs. Ready to generate answer.",
        timings["total_retrieval_s"],
    )

    return {
        "queries": queries,
        "selected": selected,
        "context_text": context_text,
        "debug": {
            "original_query": question,
            "generated_queries": queries,
            "retrieved": summarise_documents(candidate_children),
            "reranked": summarise_documents(reranked),
            "final_context": summarise_documents(selected),
        },
        "timings": timings,
        "no_results": False,
    }


def answer_question(
    question: str,
    pipeline: Dict[str, object],
    memory: InMemoryChatMessageHistory,
) -> Dict[str, object]:
    """
    Run one question through the complete Advanced RAG pipeline.

    This function is deliberately written as a short, numbered list of steps
    so that the architecture is visible at a glance rather than hidden inside
    a framework.

    Args:
        question: What the user typed.
        pipeline: The objects returned by `load_pipeline()`.
        memory: The conversation history for this session.

    Returns:
        A dictionary with:
            "answer"  - the generated answer text.
            "sources" - a list of citation strings for display.
            "debug"   - what happened at each step, for Retrieval Debug Mode.
            "timings" - wall-clock seconds per pipeline stage (for profiling).

    Raises:
        ValueError: If the question is empty.
    """
    if not question or not question.strip():
        raise ValueError("Please type a question first.")

    timings: Dict[str, float] = {}
    gemini_calls = 0
    t_total = time.perf_counter()

    # ------------------------------------------------------------------
    # Step 1: Rewrite the question (Gemini call #1, optional + time-limited).
    # Gated by ENABLE_MULTI_QUERY and MULTI_QUERY_TIMEOUT_SECS.
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    history_text = format_history(memory)
    queries = generate_query_variants(question, history_text)
    timings["query_expansion_s"] = round(time.perf_counter() - t0, 3)

    if config.ENABLE_MULTI_QUERY and len(queries) > 1:
        gemini_calls += 1

    logger.info(
        "[pipeline] Step 1 query expansion: %.2fs -> %d queries",
        timings["query_expansion_s"],
        len(queries),
    )

    # ------------------------------------------------------------------
    # Step 2: Hybrid retrieval (all FAISS + BM25 searches run in parallel).
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    candidate_children = hybrid_retrieve(
        queries,
        pipeline["vector_store"],
        pipeline["keyword_retriever"],
    )
    timings["hybrid_retrieve_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 2 hybrid retrieve: %.2fs -> %d child chunks",
        timings["hybrid_retrieve_s"],
        len(candidate_children),
    )

    if not candidate_children:
        timings["total_s"] = round(time.perf_counter() - t_total, 3)
        logger.info("[pipeline] No candidates found. Total: %.2fs", timings["total_s"])
        return {
            "answer": "I could not find anything related to that in the indexed documents.",
            "sources": [],
            "debug": {
                "original_query": question,
                "generated_queries": queries,
                "retrieved": [],
                "reranked": [],
                "final_context": [],
            },
            "timings": timings,
        }

    # ------------------------------------------------------------------
    # Step 3: Swap each small child for its larger parent chunk.
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    candidate_parents = recover_parents(candidate_children, pipeline["parent_lookup"])
    timings["recover_parents_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 3 recover parents: %.2fs -> %d parent chunks",
        timings["recover_parents_s"],
        len(candidate_parents),
    )

    # ------------------------------------------------------------------
    # Step 4: Cross-encoder reranking (CPU, local model, loaded once via lru_cache).
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    reranked = rerank_documents(question, candidate_parents)
    timings["rerank_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 4 rerank: %.2fs -> %d chunks kept",
        timings["rerank_s"],
        len(reranked),
    )

    # ------------------------------------------------------------------
    # Step 5: Drop low-scoring chunks and respect the context budget.
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    selected, context_text = refine_context(reranked)
    timings["refine_context_s"] = round(time.perf_counter() - t0, 3)

    logger.info(
        "[pipeline] Step 5 context refinement: %.2fs -> %d chunks, %d chars",
        timings["refine_context_s"],
        len(selected),
        len(context_text),
    )

    # ------------------------------------------------------------------
    # Step 6: Generate final answer (Gemini call #2, always required).
    # ------------------------------------------------------------------
    t0 = time.perf_counter()
    answer = generate_answer(question, context_text, memory)
    timings["generate_answer_s"] = round(time.perf_counter() - t0, 3)
    gemini_calls += 1

    timings["total_s"] = round(time.perf_counter() - t_total, 3)

    logger.info(
        "[pipeline] Done | total=%.2fs | gemini_calls=%d | "
        "children=%d -> parents=%d -> reranked=%d -> final=%d | context=%d chars | "
        "expansion=%.2fs retrieve=%.2fs parents=%.2fs rerank=%.2fs refine=%.2fs answer=%.2fs",
        timings["total_s"],
        gemini_calls,
        len(candidate_children),
        len(candidate_parents),
        len(reranked),
        len(selected),
        len(context_text),
        timings["query_expansion_s"],
        timings["hybrid_retrieve_s"],
        timings["recover_parents_s"],
        timings["rerank_s"],
        timings["refine_context_s"],
        timings["generate_answer_s"],
    )

    sources = [describe_source(document) for document in selected]

    return {
        "answer": answer,
        "sources": sources,
        "debug": {
            "original_query": question,
            "generated_queries": queries,
            "retrieved": summarise_documents(candidate_children),
            "reranked": summarise_documents(reranked),
            "final_context": summarise_documents(selected),
        },
        "timings": timings,
    }


def generate_answer(
    question: str,
    context_text: str,
    memory: InMemoryChatMessageHistory,
) -> str:
    """
    Ask the chat model to answer the question from the given context.

    Separating this from the retrieval steps makes the pipeline easier to
    follow, and lets you experiment with the prompt without touching
    retrieval.

    Args:
        question: The user's original question.
        context_text: The formatted context produced by refinement.
        memory: Conversation history, for natural follow-up answers.

    Returns:
        The answer text, or a readable error message if the API call fails.
    """
    try:
        # The "|" operator builds a LangChain chain:
        # prompt -> model -> plain string. Each step feeds the next.
        chain = ANSWER_PROMPT | get_chat_model() | StrOutputParser()
        answer = chain.invoke(
            {
                "question": question,
                "context": context_text,
                "history": get_recent_messages(memory),
            }
        )
        if not answer or not answer.strip():
            return "The AI model returned an empty response. Please try again."
        return answer
    except Exception as error:
        logger.error("Answer generation failed: %s", error)
        error_text = str(error)
        if "429" in error_text or "RESOURCE_EXHAUSTED" in error_text:
            provider = config.LLM_PROVIDER.upper()
            return (
                f"The {provider} API is rate-limiting this key because its "
                "request quota is exhausted. Check the provider's usage limits, "
                "switch to another configured provider/key, or retry after the "
                "quota resets."
            )
        return (
            "Sorry, the AI model request failed. Check your API key, your "
            f"internet connection and your usage limits.\n\nDetails: {error_text}"
        )


def stream_answer(
    question: str,
    context_text: str,
    memory: InMemoryChatMessageHistory,
) -> Generator[str, None, None]:
    """
    Stream the answer token-by-token from the LLM.

    This generator yields text chunks as they arrive from the API, so the
    Streamlit UI can display them incrementally using st.write_stream().
    The user sees the first words within 1-2 seconds instead of waiting for
    the full response - the single biggest perceived-latency improvement
    available without changing the pipeline logic.

    Args:
        question: The user's original question.
        context_text: The formatted context produced by refinement.
        memory: Conversation history, for natural follow-up answers.

    Yields:
        String chunks (tokens) as they arrive from the LLM.

    Note:
        If streaming fails, the caller should fall back to generate_answer().
    """
    chain = ANSWER_PROMPT | get_chat_model() | StrOutputParser()
    yield from chain.stream(
        {
            "question": question,
            "context": context_text,
            "history": get_recent_messages(memory),
        }
    )


def summarise_documents(documents: List[Document], preview_chars: int = 300) -> List[dict]:
    """
    Shrink documents into small dictionaries for the debug panel.

    Showing full chunks would flood the screen, so we show the source, the
    reranker score where available and the first few lines of text.

    Args:
        documents: Documents from any pipeline step.
        preview_chars: How much of the text to show.

    Returns:
        A list of dictionaries with "source", "score" and "preview" keys.
    """
    summaries = []
    for document in documents:
        score = document.metadata.get("rerank_score")
        summaries.append(
            {
                "source": describe_source(document),
                "score": round(score, 3) if score is not None else None,
                "preview": document.page_content[:preview_chars].strip(),
            }
        )
    return summaries
