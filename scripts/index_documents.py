"""Index company folders into ChromaDB using the same configuration as the app."""

import argparse
import os
import logging
import sys
from pathlib import Path
from dotenv import load_dotenv

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.org_profile import knowledge_base_dir, organization_from_path, validate_company_folders
from src.index_walk import is_indexable_file, prune_index_dirs

# Configure logging for the script (use safe characters for Windows console)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)

def parse_args():
    parser = argparse.ArgumentParser(description="Index documents into ChromaDB Vector RAG.")
    default_dir = knowledge_base_dir()
    parser.add_argument(
        "--dir",
        dest="directory",
        default=default_dir,
        help=f"Directory to index (default: {default_dir})",
    )
    parser.add_argument(
        "--owner",
        dest="owner",
        default=None,
        help="Optional owner username for document isolation",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--list-tags",
        action="store_true",
        help="Preview company tags and file counts without changing the index",
    )
    mode.add_argument(
        "--rebuild",
        action="store_true",
        help="Wipe the whole document index first, then index from scratch "
             "(use after moving between native and Docker runs, or to add company tags)",
    )
    mode.add_argument(
        "--reindex",
        action="store_true",
        help="Remove existing directory entries before indexing",
    )
    return parser.parse_args()

def main():
    """Main function to index documents into the vector database."""
    load_dotenv(Path(__file__).resolve().parents[1] / ".env", encoding="utf-8-sig")
    args = parse_args()

    docs_directory = os.path.abspath(args.directory)
    directory_path = Path(docs_directory)

    # Check if directory exists
    if not directory_path.is_dir():
        logger.error(f"Directory '{docs_directory}' not found!")
        logger.info(f"Please create the directory and add your documents: mkdir \"{docs_directory}\"")
        return 1

    from src.rag_vector import DEFAULT_FILE_EXTENSIONS
    files_to_index = []
    orgs = {}
    kb = knowledge_base_dir()
    try:
        validate_company_folders(kb)
    except (ValueError, OSError) as exc:
        logger.error("%s", exc)
        return 1
    for root, dirs, files in os.walk(directory_path):
        prune_index_dirs(dirs)
        for name in files:
            if is_indexable_file(name) and Path(name).suffix.lower() in DEFAULT_FILE_EXTENSIONS:
                path = Path(root) / name
                files_to_index.append(path)
                org = organization_from_path(str(path), kb)
                orgs[org] = orgs.get(org, 0) + 1
    if not files_to_index:
        logger.error("No supported files in %s. Index unchanged.", docs_directory)
        return 1
    for tag, count in sorted(orgs.items()):
        logger.info("#%s: %d file(s)", tag, count)
    if args.list_tags:
        return 0

    # Import RAGManager
    try:
        from src.rag_manager import RAGManager
        logger.info("Successfully imported RAGManager")
    except ImportError as e:
        logger.error(f"Failed to import RAGManager: {e}")
        logger.error("Make sure rag_manager.py is accessible in Python path")
        return 1

    # Initialize RAGManager
    try:
        rag_manager = RAGManager()
    except Exception as e:
        logger.error(f"Failed to initialize RAGManager: {e}")
        return 1

    if not rag_manager.vector_rag.healthy:
        logger.error("Vector search unavailable. Check ChromaDB and the embedding model. Index unchanged.")
        return 1

    if args.rebuild:
        logger.info("Wiping the document index (memories and tool index are kept)...")
        if not rag_manager.vector_rag.rebuild_index():
            logger.error("Could not wipe the document index; is ChromaDB running?")
            return 1
    elif args.reindex:
        logger.info(f"Removing prior entries for {docs_directory} before indexing...")
        removed = rag_manager.vector_rag.remove_directory(docs_directory)
        if not removed.get("success"):
            logger.error("Could not remove prior entries: %s", removed.get("message"))
            return 1

    logger.info(f"Found {len(files_to_index)} file(s) to index:")
    for file_path in files_to_index:
        logger.info(f"  - {file_path}")

    logger.info("\nStarting document indexing process...")

    try:
        result = rag_manager.index_personal_documents(
            docs_directory,
            owner=args.owner,
        )

        logger.info("\n" + "="*50)
        if result.get("success") and not result.get("failed_count"):
            logger.info("[SUCCESS] Document indexing completed successfully!")
            logger.info(f"   Indexed {result.get('indexed_count', 0)} document chunks")
        else:
            logger.error("Indexing failed. Failed chunks/files: %s", result.get("failed_count", 0))
            if "message" in result:
                logger.error(f"   Error: {result['message']}")

        # Show final statistics
        logger.info("\n" + "-"*30)
        logger.info("Database Statistics:")

        stats = rag_manager.get_stats()
        if "error" not in stats:
            for key, value in stats.items():
                logger.info(f"   {key}: {value}")
        else:
            logger.error(f"   Failed to retrieve statistics: {stats['error']}")

        logger.info("="*50)
        return 0 if result.get("success") and not result.get("failed_count") else 1

    except Exception as e:
        logger.error(f"Failed to index documents: {e}")
        return 1

if __name__ == "__main__":
    sys.exit(main() or 0)
