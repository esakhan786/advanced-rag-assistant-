"""
Streamlit user interface for the Advanced RAG project.

Run it with:
    streamlit run app.py

This file is only about the interface: showing buttons, collecting input and
printing results. All the RAG logic lives in the `src/` package, so you can
read the pipeline without wading through UI code.

Streamlit reruns this whole script from top to bottom on every click, which is
why anything we want to keep (the chat history, the loaded pipeline) is stored
in `st.session_state`.
"""

import hashlib
import logging
import time
from pathlib import Path

import streamlit as st

import config
from src.indexing import (
    build_index,
    index_exists,
    index_summary,
    update_index,
)
from src.ingestion import (
    SUPPORTED_EXTENSIONS,
    load_document,
    load_documents_from_folder,
)
from src.memory import add_exchange, clear_memory, create_memory
from src.rag_pipeline import (
    generate_answer,
    load_pipeline,
    retrieve_for_question,
    stream_answer,
)
from src.refinement import describe_source
from src.reranking import reranker_status

# Show our own INFO messages, but keep third-party libraries (httpx, faiss,
# openai) at WARNING so the terminal stays readable during a demo.
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("src").setLevel(logging.INFO)
logger = logging.getLogger(__name__)

st.set_page_config(page_title="Advanced RAG Assistant", page_icon="📚", layout="wide")


def init_session_state() -> None:
    """
    Create the session values the app needs, the first time it runs.

    Streamlit reruns the script constantly, so without this guard we would
    wipe the chat history on every single click.
    """
    if "memory" not in st.session_state:
        st.session_state.memory = create_memory()
    if "messages" not in st.session_state:
        # The pretty transcript we draw on screen. `memory` is what the LLM
        # sees; `messages` is what the user sees (it also holds the sources).
        st.session_state.messages = []
    if "pipeline" not in st.session_state:
        st.session_state.pipeline = None
    if "indexed_upload_digests" not in st.session_state:
        st.session_state.indexed_upload_digests = set()


def get_pipeline():
    """
    Load the retrieval pipeline once and reuse it for every question.

    Opening the vector store and building the BM25 index on every question
    would make the app feel slow, so the loaded objects are cached in the
    session.

    Returns:
        The pipeline dictionary from `load_pipeline()`, or None if the index
        is missing or could not be opened.
    """
    if st.session_state.pipeline is None:
        try:
            with st.spinner("Loading the index..."):
                st.session_state.pipeline = load_pipeline()
        except Exception as error:
            st.error(f"Could not load the index: {error}")
            return None

    return st.session_state.pipeline


def save_uploaded_files(
    uploaded_files, processed_digests: set[str]
) -> list[tuple[Path, str]]:
    """Save new uploads without overwriting different content under the same name."""
    config.DOCUMENTS_DIR.mkdir(parents=True, exist_ok=True)
    saved_files = []
    pending_digests = set()

    for uploaded_file in uploaded_files:
        filename = Path(uploaded_file.name).name
        if not filename:
            raise ValueError("An uploaded document must have a filename.")
        content = uploaded_file.getvalue()
        digest = hashlib.sha256(content).hexdigest()
        if digest in processed_digests or digest in pending_digests:
            continue

        destination = config.DOCUMENTS_DIR / filename
        if destination.exists():
            existing_digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if existing_digest != digest:
                destination = destination.with_name(
                    f"{destination.stem}_{digest[:12]}{destination.suffix}"
                )

        if destination.exists():
            existing_digest = hashlib.sha256(destination.read_bytes()).hexdigest()
            if existing_digest != digest:
                raise FileExistsError(
                    f"An uploaded file already exists at {destination.name} "
                    "with different content."
                )
        else:
            destination.write_bytes(content)

        saved_files.append((destination, digest))
        pending_digests.add(digest)

    return saved_files


def render_sidebar() -> tuple[bool, bool]:
    """
    Draw the sidebar: configuration, document management and chat controls.

    Returns:
        Whether retrieval details and multi-query expansion are enabled.
    """
    with st.sidebar:
        st.header(":material/folder_open: Knowledge base")
        render_document_management()

        with st.expander("Assistant settings"):
            options = ["faiss", "pinecone"]
            chosen_db = st.selectbox(
                "Vector database",
                options,
                index=options.index(config.VECTOR_DB) if config.VECTOR_DB in options else 0,
                help="FAISS runs locally. Pinecone needs an API key.",
            )
            if chosen_db != config.VECTOR_DB:
                config.VECTOR_DB = chosen_db
                st.session_state.pipeline = None

            for name, value in config.describe_settings().items():
                if name not in {"Multi-query", "Query timeout"}:
                    st.caption(f"**{name}:** {value}")

            st.caption(f"**Reranker:** {reranker_status()}")
            enable_multi_query = st.toggle(
                "Query expansion",
                value=False,
                help="Improves recall but adds an LLM request. Turn off for faster answers.",
            )
            show_debug = st.toggle(
                "Show retrieval details",
                value=False,
                help="Inspect retrieved chunks, reranking, and stage timings.",
            )

        if st.button("Clear conversation", width="stretch"):
            clear_memory(st.session_state.memory)
            st.session_state.messages = []
            st.rerun()

    return show_debug, enable_multi_query


def render_document_management() -> None:
    """Upload documents and add them to the index automatically."""

    uploaded_files = st.file_uploader(
        "Add documents",
        type=[extension.lstrip(".") for extension in sorted(SUPPORTED_EXTENSIONS)],
        accept_multiple_files=True,
        key="knowledge_base_upload",
        help="PDF, DOCX, and TXT files are indexed as soon as you upload them.",
    )

    if uploaded_files:
        process_uploaded_files(uploaded_files)

    if index_exists():
        summary = index_summary()
        st.success(
            f"{summary['children']:,} searchable chunks · "
            f"{len(summary['files'])} documents"
        )
        with st.expander(f"View indexed documents ({len(summary['files'])})"):
            for filename in summary["files"]:
                st.write(filename)
    else:
        st.info("Upload a document to create your knowledge base.")


def process_uploaded_files(uploaded_files) -> None:
    """Incrementally index new uploads and prepare retrieval for the next question."""
    processed_digests = st.session_state.indexed_upload_digests
    try:
        saved_files = save_uploaded_files(uploaded_files, processed_digests)
        if not saved_files:
            return

        with st.spinner("Reading and indexing new documents..."):
            if index_exists():
                new_documents = []
                for path, _ in saved_files:
                    new_documents.extend(load_document(path))
                if not new_documents:
                    processed_digests.update(digest for _, digest in saved_files)
                    st.warning("No searchable text was found in the uploaded files.")
                    return

                stats = update_index(new_documents)
                added_children = stats.get("added_children", stats.get("children", 0))
            else:
                all_documents = load_documents_from_folder(config.DOCUMENTS_DIR)
                if not all_documents:
                    processed_digests.update(digest for _, digest in saved_files)
                    st.warning("No searchable text was found in the uploaded files.")
                    return
                stats = build_index(all_documents)
                added_children = stats["children"]

            processed_digests.update(digest for _, digest in saved_files)
            if added_children:
                st.session_state.pipeline = load_pipeline()

        if added_children:
            st.success(
                f"Added {added_children:,} searchable chunks. "
                "Your documents are ready for questions."
            )
        else:
            st.info("These documents are already in your knowledge base.")
    except Exception as error:
        st.error(f"Could not index uploaded documents: {error}")


def render_debug_panel(debug: dict, timings: dict = None) -> None:
    """
    Show what happened inside the pipeline for this question.

    This is the main teaching feature of the app: a learner can watch the
    candidate list shrink and reorder as it moves through hybrid retrieval,
    reranking and refinement.

    Args:
        debug: The "debug" dictionary returned by `answer_question`.
        timings: Optional per-stage timing dictionary from the pipeline.
    """
    with st.expander("🔍 Retrieval details", expanded=False):
        st.markdown("**1. Original query**")
        st.write(debug["original_query"])

        st.markdown("**2. Generated queries (multi-query retrieval)**")
        for query in debug["generated_queries"]:
            st.write(f"- {query}")

        st.markdown(
            f"**3. Retrieved candidates after hybrid search "
            f"({len(debug['retrieved'])} chunks)**"
        )
        show_chunks(debug["retrieved"])

        st.markdown(
            f"**4. After cross-encoder reranking ({len(debug['reranked'])} chunks)**"
        )
        show_chunks(debug["reranked"])

        st.markdown(
            f"**5. Final context sent to the LLM ({len(debug['final_context'])} chunks)**"
        )
        show_chunks(debug["final_context"])

        if timings:
            st.markdown("**6. Pipeline latency breakdown**")
            timing_labels = {
                "query_expansion_s": "Query expansion (Gemini)",
                "hybrid_retrieve_s": "Hybrid retrieval (parallel)",
                "recover_parents_s": "Parent recovery",
                "rerank_s": "Cross-encoder reranking",
                "refine_context_s": "Context refinement",
                "generate_answer_s": "Answer generation (Gemini)",
                "total_s": "TOTAL",
            }
            for key, label in timing_labels.items():
                if key in timings:
                    val = timings[key]
                    bar = "█" * int(val * 5)
                    st.caption(f"`{label}`: **{val:.2f}s** {bar}")


def show_chunks(chunks: list, limit: int = 5) -> None:
    """
    Print a short preview of a list of chunks in the debug panel.

    Args:
        chunks: Summary dictionaries with "source", "score" and "preview".
        limit: Maximum number of chunks to print, to keep the panel readable.
    """
    if not chunks:
        st.caption("_(none)_")
        return

    for number, chunk in enumerate(chunks[:limit], start=1):
        score = f" · score {chunk['score']}" if chunk["score"] is not None else ""
        st.caption(f"{number}. **{chunk['source']}**{score}")
        st.text(chunk["preview"][:300])

    if len(chunks) > limit:
        st.caption(f"_...and {len(chunks) - limit} more_")


def render_sources(sources: list) -> None:
    """
    Print the citation list underneath an answer.

    Args:
        sources: Citation strings such as "handbook.pdf - Page 4".
    """
    if not sources:
        return

    lines = [f"{number}. {source}" for number, source in enumerate(sources, start=1)]
    st.markdown("**Sources:**\n\n" + "\n".join(lines))


def generate_streaming_answer(question: str, context_text: str, memory) -> str:
    """Stream an answer when possible, and show a readable fallback on failure."""
    try:
        answer = st.write_stream(stream_answer(question, context_text, memory))
        if answer and answer.strip():
            return answer
        logger.warning("Answer streaming returned no text. Falling back to a normal request.")
    except Exception as error:
        logger.warning(
            "Answer streaming failed (%s). Falling back to a normal request.",
            error,
        )

    answer = generate_answer(question, context_text, memory)
    st.markdown(answer)
    return answer


def main() -> None:
    """
    Draw the page and handle one chat turn per rerun.
    """
    init_session_state()

    show_debug, enable_multi_query = render_sidebar()

    if config.LLM_PROVIDER == "gemini":
        has_key = bool(config.GEMINI_API_KEY)
        provider_name = "Gemini"
        key_var = "GEMINI_API_KEY"
    elif config.LLM_PROVIDER == "groq":
        has_key = bool(config.GROQ_API_KEY)
        provider_name = "Groq"
        key_var = "GROQ_API_KEY"
    else:
        has_key = bool(config.OPENAI_API_KEY)
        provider_name = "OpenAI"
        key_var = "OPENAI_API_KEY"

    if not has_key:
        st.warning(
            f"No {provider_name} API key found. Add `{key_var}=...` to your `.env` file, then restart the app."
        )
        return

    if not index_exists():
        st.info(
            "Upload a PDF, DOCX, or TXT from the sidebar. It will be indexed "
            "automatically, and you can ask questions as soon as processing finishes."
        )
        return

    st.title("Advanced RAG Assistant")
    st.caption(
        "Automatic incremental indexing · Hybrid search · "
        "Citation-backed answers"
    )

    # Redraw the conversation so far. Streamlit forgets the screen on every
    # rerun, so we repaint it from st.session_state.messages each time.
    for message in st.session_state.messages:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            if message["role"] == "assistant":
                render_sources(message.get("sources", []))
                if show_debug and message.get("debug"):
                    render_debug_panel(message["debug"])

    pipeline = get_pipeline()
    if pipeline is None:
        return

    question = st.chat_input("Ask a question about your documents...")
    if not question:
        return

    st.session_state.messages.append({"role": "user", "content": question})
    with st.chat_message("user"):
        st.markdown(question)

    with st.chat_message("assistant"):
        # Phase 1: All fast CPU-bound steps run under a spinner.
        # Phase 2: Gemini response streams token-by-token (no blocked wait).
        try:
            with st.spinner("Retrieving and ranking relevant passages..."):
                retrieval = retrieve_for_question(
                    question,
                    pipeline,
                    st.session_state.memory,
                    enable_multi_query=enable_multi_query,
                )
        except Exception as error:
            st.error(f"Something went wrong during retrieval: {error}")
            return

        if retrieval["no_results"]:
            answer_text = "I could not find anything related to that in the indexed documents."
            st.markdown(answer_text)
            render_sources([])
            if show_debug:
                render_debug_panel(retrieval["debug"], retrieval.get("timings"))
        else:
            # Phase 2: stream the Gemini answer live.
            if config.ENABLE_STREAMING:
                t0 = time.perf_counter()
                with st.spinner("Generating answer..."):
                    answer_text = generate_streaming_answer(
                        question, retrieval["context_text"], st.session_state.memory
                    )
                retrieval["timings"]["generate_answer_s"] = round(
                    time.perf_counter() - t0, 3
                )
                retrieval["timings"]["total_s"] = round(
                    retrieval["timings"].get("total_retrieval_s", 0)
                    + retrieval["timings"]["generate_answer_s"],
                    3,
                )
            else:
                answer_text = generate_answer(
                    question, retrieval["context_text"], st.session_state.memory
                )
                st.markdown(answer_text)

            sources = [describe_source(doc) for doc in retrieval["selected"]]
            render_sources(sources)
            if show_debug:
                render_debug_panel(retrieval["debug"], retrieval.get("timings"))

        result_answer = answer_text if "answer_text" in locals() else "(no answer)"
        result_sources = sources if ("sources" in locals() and not retrieval["no_results"]) else []

    # Save the turn in both places: the LLM's memory and the on-screen log.
    _final_answer = answer_text if "answer_text" in locals() else ""
    _final_sources = sources if ("sources" in locals() and not retrieval["no_results"]) else []
    _final_debug = retrieval["debug"] if "retrieval" in locals() else {}

    add_exchange(st.session_state.memory, question, _final_answer)
    st.session_state.messages.append(
        {
            "role": "assistant",
            "content": _final_answer,
            "sources": _final_sources,
            "debug": _final_debug,
        }
    )


if __name__ == "__main__":
    main()
