#!/usr/bin/env python3
"""kb_ask.py - ask the local model a question about the knowledge base.

The model gets three read-only tools:
  sql          a SELECT on the catalog, run as role kb_reader in a read-only transaction
  search_text  full-text search over derived text (chats, documents), with snippets
  read_lines   lines of one derived section, optionally only those matching a regex
It loops (call tools, read results) until it answers. The schema it sees is read from the
database's own comments, so the prompt stays correct when the schema grows.

Talks to llama-server and kb-db through `docker exec`; no ports or passwords needed.
  kb_ask.py "Which photos with Manu were taken in Tbilisi?"
  kb_ask.py -v "..."      also print every tool call and a short result preview
"""
import argparse
import datetime as dt
import json
import shlex
import subprocess
import sys

from kbtools import CONVENTIONS, CUT_NOTE, DEFAULT_PSQL, KB, MAX_RESULT, TOOLS

DEFAULT_LLM = ("docker exec -i llama-server curl -sS --max-time 600 -H Content-Type:application/json "
               "--data-binary @- http://localhost:8000/v1/chat/completions")

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--model", default="qwen3.8-flash-next-UD")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--psql", default=DEFAULT_PSQL)
    ap.add_argument("--llm", default=DEFAULT_LLM, help="command that reads a chat-completions request on stdin")
    a = ap.parse_args()
    kb = KB(a.psql)

    system = (f"You answer questions about the owner's personal knowledge base (photos, chats, documents). "
              f"Today is {dt.date.today():%Y-%m-%d}. Use the tools to look things up; never guess facts that "
              "are not in tool results. Plan briefly, query, then answer. Cite sources as file paths "
              "(item.uri for files, derived.md_path for chats) and dates. If the data does not answer the "
              "question, say so and say what is missing. Answer in the language of the question.\n\n"
              f"{CONVENTIONS}\nSchema:\n{kb.schema_text()}")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": a.question}]
    tools = {"sql": kb.sql, "search_text": kb.search_text, "read_lines": kb.read_lines}

    for step in range(a.max_steps):
        req = {"model": a.model, "messages": messages, "tools": TOOLS, "temperature": 0.3, "max_tokens": 4096}
        r = subprocess.run(shlex.split(a.llm), input=json.dumps(req), capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"LLM call failed: {r.stderr.strip()[-300:]}")
        try:
            msg = json.loads(r.stdout)["choices"][0]["message"]
        except (ValueError, KeyError, IndexError):
            sys.exit(f"unexpected LLM response: {r.stdout[:300]}")
        calls = msg.get("tool_calls") or []
        if not calls:
            print(msg.get("content") or "(no answer)")
            return
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"].get("arguments") or "{}")
                result = tools[name](**args) if name in tools else f"error: unknown tool {name}"
            except Exception as e:  # report tool errors back to the model so it can correct itself
                args, result = locals().get("args", {}), f"error: {e}"
            result = result if len(result) <= MAX_RESULT else result[:MAX_RESULT] + CUT_NOTE
            if a.verbose:
                print(f"[{step + 1}] {name} {json.dumps(args, ensure_ascii=False)[:300]}", file=sys.stderr)
                print("    " + result[:300].replace("\n", "\n    "), file=sys.stderr)
            messages.append({"role": "tool", "tool_call_id": c.get("id", name), "content": result})
    print("(stopped: too many steps without an answer)")


if __name__ == "__main__":
    sys.exit(main())
