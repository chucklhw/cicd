import os, re, sys, json, fnmatch, urllib.request, urllib.error

pat = os.environ["PAT"]
repo = os.environ["REPO"]
pr_number = os.environ["PR_NUMBER"].strip().lstrip("#")

gh_headers = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {pat}",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json"
}

# 1. Fetch PR metadata to verify existence and get head_sha
pr_url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"
req_pr = urllib.request.Request(pr_url, headers=gh_headers)
with urllib.request.urlopen(req_pr, timeout=60) as resp:
    pr_data = json.loads(resp.read().decode("utf-8"))
    head_sha = pr_data["head"]["sha"]
    pr_title = pr_data["title"]

# 2. Fetch raw Unified Diff of the PR
diff_headers = gh_headers.copy()
diff_headers["Accept"] = "application/vnd.github.v3.diff"
req_diff = urllib.request.Request(pr_url, headers=diff_headers)
with urllib.request.urlopen(req_diff, timeout=60) as resp:
    raw_diff = resp.read().decode("utf-8", errors="ignore")

# 3. Parse diff into hunks. Each new-file line gets a number; valid_lines[path][n] = line text
BATCH_CHARS = int(os.environ.get("BATCH_CHARS", "8000"))
MAX_BATCHES = int(os.environ.get("MAX_BATCHES", "5"))
# Files not worth reviewing: lock files, minified/generated output, snapshots
IGNORE_PATTERNS = ["*.lock", "package-lock.json", "pnpm-lock.yaml", "*.min.js", "*.min.css", "*.map",
                   "*.snap", "dist/*", "build/*", "node_modules/*", "*/dist/*", "*/build/*", "*/node_modules/*"]

def is_ignored(path):
    return any(fnmatch.fnmatch(path, p) or fnmatch.fnmatch(os.path.basename(path), p) for p in IGNORE_PATTERNS)

valid_lines = {}
hunks = []  # {"path": str, "lines": [annotated line, ...]}
ignored_files = []
current_file, cur, in_hunk, new_line_num = None, None, False, 0

for line in raw_diff.splitlines():
    if line.startswith("diff --git "):
        current_file, in_hunk = None, False
    elif not in_hunk and line.startswith("+++ "):
        current_file = line[6:].strip() if line.startswith("+++ b/") else None
        if current_file:
            valid_lines.setdefault(current_file, {})
    elif line.startswith("@@ ") and current_file:
        match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
        if match:
            new_line_num, in_hunk = int(match.group(1)), True
            cur = {"path": current_file, "lines": []}
            if is_ignored(current_file):
                if current_file not in ignored_files:
                    ignored_files.append(current_file)
            else:
                hunks.append(cur)
    elif in_hunk and current_file:
        if line.startswith("\\"):
            continue  # "\ No newline at end of file"
        if line.startswith("-"):
            cur["lines"].append(f"[Deleted] {line}")
        else:
            cur["lines"].append(f"[Line {new_line_num}] {line}")
            valid_lines[current_file][new_line_num] = line[1:].strip()
            new_line_num += 1

# 3b. Pack hunks into batches of at most BATCH_CHARS (oversized hunks are split by lines)
def chunk_hunk(h):
    out, buf, size = [], [], 0
    for ln in h["lines"]:
        if buf and size + len(ln) + 1 > BATCH_CHARS:
            out.append({"path": h["path"], "lines": buf})
            buf, size = [], 0
        buf.append(ln)
        size += len(ln) + 1
    if buf:
        out.append({"path": h["path"], "lines": buf})
    return out

def render(h):
    return f"=== File: {h['path']} ===" + chr(10) + chr(10).join(h["lines"])

batches, cur_batch, cur_size = [], {"texts": [], "paths": []}, 0
for h in hunks:
    for piece in chunk_hunk(h):
        text = render(piece)
        if cur_batch["texts"] and cur_size + len(text) + 1 > BATCH_CHARS:
            batches.append(cur_batch)
            cur_batch, cur_size = {"texts": [], "paths": []}, 0
        cur_batch["texts"].append(text)
        if piece["path"] not in cur_batch["paths"]:
            cur_batch["paths"].append(piece["path"])
        cur_size += len(text) + 1
if cur_batch["texts"]:
    batches.append(cur_batch)

if not batches:
    print("No diff content to review.")
    sys.exit(0)

# Batches beyond MAX_BATCHES are not reviewed; remember which files that affects
reviewed_paths = {p for b in batches[:MAX_BATCHES] for p in b["paths"]}
skipped_paths = []
for b in batches[MAX_BATCHES:]:
    for p in b["paths"]:
        if p not in skipped_paths:
            skipped_paths.append(p)
skipped = len(batches) - MAX_BATCHES
batches = batches[:MAX_BATCHES]

# 3c. Fetch review threads already marked resolved, so the same issue is not raised again.
# A thread's commented line is the last line of its diffHunk; it is matched by path + line text.
owner, name = repo.split("/", 1)
query = """query($owner: String!, $name: String!, $pr: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $pr) {
    reviewThreads(first: 100) { nodes { isResolved path comments(first: 1) { nodes { body diffHunk } } } }
  } } }"""
gql_payload = {"query": query, "variables": {"owner": owner, "name": name, "pr": int(pr_number)}}
req_gql = urllib.request.Request("https://api.github.com/graphql", data=json.dumps(gql_payload).encode("utf-8"),
                                 headers=gh_headers, method="POST")
with urllib.request.urlopen(req_gql, timeout=60) as resp:
    threads = json.loads(resp.read().decode("utf-8"))["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]

resolved = []  # {"path", "code", "body"}
for t in threads:
    if t["isResolved"] and t["comments"]["nodes"]:
        first = t["comments"]["nodes"][0]
        hunk_lines = (first.get("diffHunk") or "").splitlines()
        code = hunk_lines[-1][1:].strip() if hunk_lines else ""
        resolved.append({"path": t["path"], "code": code, "body": first["body"]})
resolved_keys = {(r["path"], r["code"]) for r in resolved if r["code"]}

# 4. Call the local Ollama server (OpenAI-compatible API), one call per batch
models_url = "http://localhost:11434/v1/chat/completions"
models_headers = {"Content-Type": "application/json"}

system_prompt = chr(10).join([
    "You are a senior LangGraph for TypeScript (@langchain/langgraph) architect. Review the following Pull Request diff "
    "(each line prefixed with [Line X] indicates the exact line number in the new file).",
    "Strictly output valid JSON with the following schema:",
    "1. \"summary\": string, short review summary in Markdown.",
    "2. \"comments\": array of inline issue objects, each containing:",
    "   - \"path\": string, relative file path (exactly as shown in the \"=== File: ... ===\" header)",
    "   - \"line\": integer, the [Line X] number of the exact line the issue is on (never a [Deleted] line)",
    "   - \"code\": string, the exact text of that line, copied without the [Line X] prefix or the leading +/space",
    "   - \"body\": string, specific issue explanation and fix suggestion in Markdown",
    "Only comment on real problems. Return an empty array [] for comments if no obvious issues are found. "
    "Write the summary and every comment in clear, professional Australian English (for example 'behaviour', 'initialise'). "
    "Use short plain sentences that a developer can read at a glance: say what the problem is, why it matters, "
    "and how to fix it. Do not use any other language.",
])

def review_batch(text, paths):
    user_parts = [f"PR Title: {pr_title}", ""]
    done = [r for r in resolved if r["path"] in paths]
    if done:
        user_parts.append("These issues were raised before and have been resolved. Do not raise them again:")
        user_parts += [f"- {r['path']}: `{r['code']}` - {r['body'][:300]}" for r in done]
        user_parts.append("")
    user_parts += ["Annotated Diff:", "```diff", text, "```"]
    payload = {
        "model": os.environ["AI_MODEL"],
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": chr(10).join(user_parts)}
        ],
        "temperature": 0.2
    }
    req = urllib.request.Request(models_url, data=json.dumps(payload).encode("utf-8"), headers=models_headers, method="POST")
    with urllib.request.urlopen(req, timeout=1500) as resp:
        return json.loads(json.loads(resp.read().decode("utf-8"))["choices"][0]["message"]["content"])

NL = chr(10)
summaries, raw_comments, failed = [], [], 0
for i, batch in enumerate(batches, 1):
    print(f"Reviewing batch {i}/{len(batches)}")
    try:
        r = review_batch(NL.join(batch["texts"]), batch["paths"])
    except Exception as e:  # network error, timeout or invalid JSON: skip this batch, keep the rest
        print(f"Batch {i} failed: {e}")
        failed += 1
        continue
    if r.get("summary"):
        summaries.append(str(r["summary"]))
    raw_comments.extend(c for c in r.get("comments", []) if isinstance(c, dict))

# 5. Anchor each comment to the exact line: the quoted code must match the line's real text
def resolve_line(path, line, code):
    lines = valid_lines.get(path)
    if not lines:
        return None
    code = (code or "").strip()
    if code:
        matches = [n for n, t in lines.items() if t == code]
        if matches:
            return min(matches, key=lambda n: abs(n - line)) if isinstance(line, int) else matches[0]
        return None  # quoted code does not exist in the diff: do not guess
    return line if isinstance(line, int) and line in lines else None

filtered_comments, unplaced, seen, already_resolved = [], [], set(), 0
for c in raw_comments:
    path, line, body = c.get("path"), c.get("line"), str(c.get("body", "")).strip()
    n = resolve_line(path, line, c.get("code"))
    if n is not None and (path, valid_lines[path][n]) in resolved_keys:
        already_resolved += 1  # same file and line text as a resolved thread: do not raise again
    elif n is not None:
        if (path, n, body) not in seen:
            seen.add((path, n, body))
            filtered_comments.append({"path": path, "line": n, "side": "RIGHT", "body": body})
    else:
        unplaced.append(f"- `{path}`" + (f" (line {line})" if line else "") + f": {body}")

# 6. Post summary and inline comments via Pull Request Reviews API
review_url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/reviews"
summary = f"### AI Code Review (via Ollama: {os.environ['AI_MODEL']})" + NL + NL + (NL + NL).join(summaries)
# Passed: the whole diff was reviewed and no new issue was found
if not filtered_comments and not unplaced and not failed and skipped <= 0:
    summary = "## ✅ AI Code Review Approved" + NL + NL + "No new issues found in this pull request." + NL + NL + summary
if already_resolved:
    summary += NL + NL + f"> {already_resolved} issue(s) matching previously resolved comments were not raised again."
if skipped > 0:
    names = NL.join(f"> - `{p}`" + (" (partially reviewed)" if p in reviewed_paths else "") for p in skipped_paths)
    summary += NL + NL + f"> Note: the diff was too large; these files were not fully reviewed:" + NL + names
if ignored_files:
    summary += NL + NL + "> Ignored (lock/generated files): " + ", ".join(f"`{p}`" for p in ignored_files)
if failed:
    summary += NL + NL + f"> Note: {failed} batch(es) failed and were not reviewed."
if unplaced:
    summary += NL + NL + "#### Comments not anchored to a diff line" + NL + NL.join(unplaced)

def post(body, comments):
    payload = {"commit_id": head_sha, "body": body, "event": "COMMENT", "comments": comments}
    req = urllib.request.Request(review_url, data=json.dumps(payload).encode("utf-8"), headers=gh_headers, method="POST")
    with urllib.request.urlopen(req, timeout=60):
        pass

try:
    post(summary, filtered_comments)
    print(f"PR Review posted. Inline comments: {len(filtered_comments)}, unanchored: {len(unplaced)}")
except urllib.error.HTTPError as e:
    print("Inline review rejected:", e.read().decode("utf-8"))
    # Fall back: post everything in the review body so nothing is lost
    extra = NL.join(f"- `{c['path']}` (line {c['line']}): {c['body']}" for c in filtered_comments)
    if extra:
        summary += NL + NL + "#### Inline comments (fallback)" + NL + extra
    post(summary, [])
    print("Posted fallback review without inline comments.")
