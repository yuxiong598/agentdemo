from argparse import ArgumentParser
from pathlib import Path

from pythonproject9.config import AlertSettings, KnowledgeSettings
from pythonproject9.knowledge.vectors import BGE_MODEL, load_bge


def main() -> None:
    parser = ArgumentParser(description="Download and verify the local OpsAgent BGE model.")
    parser.add_argument("--cache-dir", type=Path)
    args = parser.parse_args()
    settings = KnowledgeSettings()
    cache_dir = args.cache_dir or settings.bge_cache_dir or AlertSettings().db_path.with_name("bge-cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    model = load_bge(cache_dir, local_files_only=False)
    probe = next(iter(model.query_embed("HTTP 503 容器健康检查")))
    print(f"{BGE_MODEL} ready at {cache_dir.resolve()} ({len(probe)} dimensions)")


if __name__ == "__main__":
    main()
