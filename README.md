# Recall: AI Flashcard Generator

Recall turns study notes (pasted text, Markdown or PDF) into flashcards with Gemini. It runs a multi-stage pipeline: the model lists facts with quotes, audits its own list, drafts cards, reviews them and repairs gaps, with Python checks in between (for example, every quote must appear in the source).

For how the pipeline works and how it compares with single-prompt generation, read the report: [AI Hallucination and Accuracy in Language Processing and Generating: Single-Pass Prompting vs. a Multi-Stage Pipeline](https://docs.google.com/document/d/1R9PclENGF-HV2xxtpLMnXZ0fnM3Z2xCXswFg3h8OOqE/edit).

## Quick start

You need Python 3.10 or newer and a free Gemini API key from [Google AI Studio](https://aistudio.google.com/app/apikey).

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
pip install -e .
python3 run.py
```

The app opens at `http://127.0.0.1:5000`. Paste your Gemini key into the app when asked, or copy `.env.example` to `.env` and set `GEMINI_API_KEY`. Stop the server with `Ctrl+C`.

Your notes are sent to the Gemini API to generate cards. Never commit `.env`.

## Tests

```bash
pip install -e ".[dev]"
pytest
```
