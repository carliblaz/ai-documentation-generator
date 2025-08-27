# Multi-language Repository Documentation Generator (MVP)

This is a simple **repository scanner** that generates project documentation in either:

- **HTML format** (single-page, self-contained site)  
- **Antora component format** (AsciiDoc + `antora.yml`, suitable for integration into an Antora site)

It scans code and config files in many languages (Python, JavaScript/TypeScript, Go, PHP, Rust, Java, Kotlin, C#, C/C++, Ruby, Lua, Swift, Shell, SQL, GraphQL, Proto, Dockerfile, Makefile, YAML, JSON, TOML, INI, XML, HTML, CSS, Markdown, …) and extracts:

- Functions, classes, methods (best effort with regex/AST)
- Environment variables (`os.getenv`, `process.env`, `System.getenv`, `ENV[...]`, `ARG/ENV` in Dockerfile, `env:` in K8s YAML, etc.)
- Entrypoints (e.g. `main()` functions, `if __name__ == "__main__"`, Node.js `require.main`)
- Config summaries (Dockerfile base image/ports, Kubernetes deployment info, Make targets, SQL schema, etc.)
- Metadata (`README.md`, `requirements.txt`, `pyproject.toml`, `package.json`, `composer.json`, `go.mod`)

Optionally, it can call a **vLLM/OpenAI-compatible endpoint** to generate a natural-language project summary.

---

## Requirements

- Python **3.9+** (Python 3.11+ recommended for TOML parsing)
- No third-party dependencies (pure stdlib)
- (Optional) Running [vLLM](https://github.com/vllm-project/vllm) or any OpenAI-compatible server if you want the LLM-generated summary

---

## Usage

### Generate standalone HTML docs

```bash
chmod +x generate_docs.py

# Basic usage (scan current folder, output to ./docs/index.html)
./generate_docs.py --repo . --out docs --no-llm


# Using LLM
./generate_docs.py \
  --repo ../../path/to/project \
  --out docs \
  --endpoint http://localhost:8000 \
  --model Qwen2.5-7B-Instruct

# Antora output
./generate_docs.py \
  --repo ../../path/to/project \
  --antora \
  --component-name my-project \
  --component-version dev \
  --antora-out docs-antora \
  --no-llm
```

# Command-line options
```bash
--repo PATH            Path to repository root (default: current dir)
--out PATH             Output dir for HTML (default: docs)
--title TITLE          Title for HTML page
--no-llm               Disable LLM summary
--endpoint URL         vLLM/OpenAI-compatible server base URL
--model NAME           Model name at endpoint
--api-key TOKEN        API key (or set VLLM_API_KEY env var)
--timeout SECS         Timeout for LLM call (default: 30)
--retries N            Retries for LLM call (default: 1)

--antora               Output Antora component instead of HTML
--antora-out PATH      Destination dir for Antora component (default: docs-antora)
--component-name NAME  Antora component name (default: repo folder name)
--component-version V  Antora component version (default: dev)
```