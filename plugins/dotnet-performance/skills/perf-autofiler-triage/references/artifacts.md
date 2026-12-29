# Publishing evidence as GitHub artifacts

GitHub **pull request artifacts** (public preview) attach a Markdown document, which can carry images and videos, or a rendered HTML report to a pull request's **Artifacts** tab. Each artifact is tied to a commit, and publishing again under the same name updates it. **Issue artifacts** attach `generic`, `link`, `plan` or `embedded_html` documents to an issue. Both are reachable through the REST API (`X-GitHub-Api-Version: 2026-03-10`); PR artifacts also have the `gh-pr-artifact` CLI extension and GitHub MCP Server v2.3.0+ (feature `pull_request_artifacts`, off by default).

Docs:
- [Pull request artifacts](https://docs.github.com/en/pull-requests/reference/pull-request-artifacts) and [how to add them](https://docs.github.com/en/pull-requests/how-tos/review-pull-requests/adding-artifacts-to-a-pull-request)
- [REST: pull request artifacts](https://docs.github.com/en/rest/pulls/artifacts)
- [REST: issue artifacts](https://docs.github.com/en/rest/issues/artifacts)

## Opt in first

Each account enables the preview itself: profile picture → **Feature preview** → **Pull Request Artifacts** → **Enable**. Assume reviewers need to enable it too before they see the tab. Link the artifact from the comment rather than relying on the tab.

## Artifact or comment?

| Use | For |
|---|---|
| **Comment** (the Step 7 template) | The short verdict: attribution, confidence, what's not established, recommendation. It's what people read and what notifications carry. Link the artifact from it. |
| **HTML artifact** (`perf-report-html.py`, `spmi-report-html.py`) | The full evidence: the step timeline and probe overlays, the sortable per-test table with BDN classes and verdicts, panels (mode split, per-GC cost), asm-diff histograms and top methods, provenance. |
| **Markdown artifact** (`OUT.md` + `--attach OUT-fig1.png`) | When HTML isn't wanted, or for a generic issue artifact. It has the same content, with the per-test table cut to the largest moves. |

On a perf-autofiling issue, the comment stays the deliverable; an issue artifact is optional. On a fix PR, put the lab or SPMI evidence in an artifact named for what it shows, such as `perf-lab-analysis` or `superpmi-asmdiffs`, and republish under that name when the evidence changes.

## Build, check, dry-run, publish

```bash
S=<perf-autofiler-triage>/scripts
python3 $S/perf-report-html.py steps.json --out rep/83858 --series series.tsv --figure "Lab steps=steps-83858.svg" \
    --bdn interp=bdn.json --summary verdict.md --step-note "20261213.2=layout state (medium-high)" \
    [--mode-split ms.json] [--gc-cost gc.json] --kql 11 --kql 14
python3 <wasm-jit-codegen-diff>/scripts/spmi-report-html.py spmi/diff_summary*.json --out rep/asmdiffs   # or x64 summary.json
python3 $S/publish-artifact.py --check rep/83858.html                                 # self-contained + sensitivity
python3 $S/publish-artifact.py --pr <PR URL> --name perf-lab-analysis --html rep/83858.html --dry-run
python3 $S/publish-artifact.py --issue <issue URL> --name "Lab analysis" --html rep/83858.html --dry-run
```

- **Routes:** for a PR, `publish-artifact.py` uses `gh pr-artifact publish` when the extension is installed (`gh extension install github/gh-pr-artifact`), and the REST `PUT` otherwise. The REST route can't `--attach`.
- **Commit:** a PR artifact is tied to the PR's head commit unless `--commit` names another; pass the commit the evidence describes.
- **Issue artifacts:** the script looks for an existing artifact of the same name and updates it (PATCH), else creates one (POST).
- **Never publish without the user's approval**, the same rule as comments. `--dry-run` publishes nothing; use it to show the user what would go out.

## Self-contained HTML

Both report scripts write one file with inline CSS, SVG and a little JS. It has no external scripts, styles, fonts, images, frames, forms, workers or network calls, and it reads with JS off. `publish-artifact.py` rejects anything else.

Issue artifact previews document their sandbox: inline CSS and JS, `data:`/`blob:` images and fonts; no external dependencies, network requests, forms, nested frames, workers or audio/video. The PR artifact docs don't describe theirs yet, so assume at least the same restrictions. A report around 2 MB (#83858: 2,669 test rows) is fine locally, but the size limit isn't documented. Trim with `--md-rows`, or leave out `--all-tests`, if publishing fails.

## Data sensitivity

Publish only what we'd already post publicly in a comment on that repository:
- Lab numbers, build names, commits and public PR links are fine; dotnet/performance and dotnet/runtime are public, and the autofiler posts the same data.
- **Never:** credentials, SAS URLs, Helix job API links with tokens, internal AzDO links, or internal-only pipeline details. `publish-artifact.py` refuses anything that looks like a credential and warns on local paths and internal links. `--allow-warnings` is only for content you've checked is public.
- The report scripts list inputs by file name and hash, never by local path. `--diffs` and `--provenance` values are printed as given, so use relative paths or public URLs.
- An artifact on a public repository is as public as a comment. Anything internal-only (Viper probe details, internal builds) goes in a private repo or stays local.

## What a real publish showed (Dec 2026, private repo, PR author)

Four artifacts were published to a draft PR in a private repo: two HTML reports over REST, and one Markdown and one HTML report through `gh pr-artifact`.
- **Both routes work.** REST `PUT .../pulls/N/artifacts/NAME` returns the artifact number. `gh pr-artifact publish` prints `created<TAB>NUMBER<TAB>NAME<TAB>FILE`. Both tie the artifact to the PR head commit by default, and `gh pr-artifact list N -R OWNER/REPO` shows them.
- **Size:** 1.8 MB (extension) and 2.0 MB (REST) HTML bodies were accepted.
- **Storage:** HTML is stored byte-for-byte; nothing is sanitized at write time.
- **Markdown attachments:** the extension uploads each `--attach` file and rewrites its local path in the stored body to a `https://github.com/user-attachments/assets/...` URL.
- **CLI details beyond the docs:**
  - `gh pr-artifact publish PR FILE#NAME ...` publishes several files at once;
  - `--type generic|embedded_html` overrides the type;
  - `--attach FILE#ALT` sets alt text;
  - `--commit ""` leaves an artifact unassociated;
  - `edit --restore-version` restores an earlier version;
  - `view` and `delete` exist too;
  - the artifact type can't change under an existing name.
- **Public repo (dotnet/runtime#131174, 2026-12-18):** a 1.8 MB `spmi-report-html.py` report was published through the extension by the PR's author, a dotnet org member, and stored byte-identical (sha256 checked).
  - **Signed-out visitors can't see it.** `https://github.com/dotnet/runtime/pull/131174/artifacts` redirects to the PR's conversation page, and the page has no Artifacts link.
  - So a comment that links the artifact only helps signed-in readers with the preview. Keep the verdict and the key numbers in the comment itself.

## Not verified yet

- Who else can publish (the author of the PR could, on a private repo): the REST docs say writes need "permission to write pull request artifacts". Whether a non-author with read access can publish to a public repo's PR, or whether it takes triage/write, hasn't been tested.
- The PR artifact HTML sandbox (CSP, whether inline JS runs) and the size limit aren't documented.
- Whether signed-in reviewers without the preview see the tab. Signed-out visitors don't; see above.
- Rendering inside the Artifacts tab (needs a signed-in browser): whether inline JS runs, and how the report sits in the frame. The reports render in Chrome in light and dark, and their tables are server-side, so they read even if scripts are blocked.
- Issue artifacts: only dry runs so far.
