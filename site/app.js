/* Wise Memory (wisemem.ai) — Pure static client script.
   Zero inline event handlers; strict CSP `script-src 'self'` compliant. */

(function () {
  "use strict";

  const OWNER_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
  const REPO_RE = /^[A-Za-z0-9._-]{1,100}$/;

  // Verified Day-1 `wisemem scan --max-commits 2000` snapshots from docs/BENCHMARK.md Part 3
  // Grades & scores match cloud/wisemem_saas/grader.py:compute_heuristic_grade exactly.
  const VERIFIED_SAMPLES = {
    "openclaw/openclaw": {
      full_name: "openclaw/openclaw",
      grade: "F",
      score: 40,
      commits_scanned: 2000,
      reverts: 8,
      fixes: 1520,
      model_prompt_commits: 125,
      hotspots_total: 6376,
      runners: ["vitest"],
      top_hotspot: "apps/.i18n/native-source.json",
      note: "Verified Day-1 wisemem scan snapshot (docs/BENCHMARK.md Part 3, 2,000 non-merge commits)."
    },
    "pydantic/pydantic": {
      full_name: "pydantic/pydantic",
      grade: "F",
      score: 45,
      commits_scanned: 2000,
      reverts: 20,
      fixes: 416,
      model_prompt_commits: 5,
      hotspots_total: 440,
      runners: ["pytest"],
      top_hotspot: "pydantic/type_adapter.py (exact file of reverted PR #13890)",
      note: "Verified Day-1 wisemem scan snapshot (docs/BENCHMARK.md Part 3, 2,000 non-merge commits)."
    },
    "encode/httpx": {
      full_name: "encode/httpx",
      grade: "D",
      score: 65,
      commits_scanned: 1488,
      reverts: 4,
      fixes: 135,
      model_prompt_commits: 0,
      hotspots_total: 63,
      runners: ["pytest"],
      top_hotspot: "httpx/_utils.py (exact file of reverted PR #2523)",
      note: "Verified Day-1 wisemem scan snapshot (docs/BENCHMARK.md Part 3, 1,488 non-merge commits)."
    },
    "fastapi/fastapi": {
      full_name: "fastapi/fastapi",
      grade: "D",
      score: 65,
      commits_scanned: 2000,
      reverts: 1,
      fixes: 110,
      model_prompt_commits: 53,
      hotspots_total: 92,
      runners: ["pytest"],
      top_hotspot: "scripts/lint.sh",
      note: "Verified Day-1 wisemem scan snapshot (docs/BENCHMARK.md Part 3, 2,000 non-merge commits)."
    }
  };

  // Sample Model-Upgrade Workbench records illustrating strict separation between
  // test-measured `reverified` and human manual `review_status`.
  const WORKBENCH_ITEMS = [
    {
      id: "2026-10-14-8a4f1c2e",
      repo: "payments-core",
      problem: "chf-invoice-rounding",
      what: "Sum raw CHF line items before rounding to 0.05 increment",
      files: ["src/billing/rounding.py"],
      recorded_model: "claude-3.5-sonnet",
      fixed_cases: ["tests/test_billing.py::test_chf_rounding_005"],
      reverified_models: ["claude-opus-4-6"],
      reverified_by: { "claude-opus-4-6": "2026-12-08-9e2b7710" },
      review_status: "pending_review"
    },
    {
      id: "2026-10-29-3c7d910a",
      repo: "voice-gateway",
      problem: "carrier-billing-cutoff",
      what: "Keep standard trunk silence cutoff below 5.5s even during account-number lookup",
      files: ["prompts/voice_agent.md", "src/voice/silence.py"],
      recorded_model: "gpt-4.1",
      fixed_cases: ["evals/carrier_cutoff::test_standard_trunk_under_6s"],
      reverified_models: [],
      reverified_by: {},
      review_status: "acknowledged"
    },
    {
      id: "2026-11-11-5f01b4e9",
      repo: "pricing-api",
      problem: "utm-b2b-cache-key",
      what: "Strip utm_* params from cache keys except utm_source=partner_b2b",
      files: ["src/pricing/cache.py"],
      recorded_model: "claude-3.7-sonnet",
      fixed_cases: ["tests/test_cache.py::test_partner_b2b_reseller_pricing"],
      reverified_models: [],
      reverified_by: {},
      review_status: "pending_review"
    }
  ];

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "className") {
          node.className = attrs[k];
        } else if (k === "textContent") {
          node.textContent = attrs[k];
        } else {
          node.setAttribute(k, attrs[k]);
        }
      });
    }
    if (children) {
      children.forEach(function (child) {
        if (typeof child === "string") {
          node.appendChild(document.createTextNode(child));
        } else if (child) {
          node.appendChild(child);
        }
      });
    }
    return node;
  }

  function validateSlug(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed || trimmed.indexOf("://") !== -1 || trimmed.indexOf("@") !== -1 || trimmed.indexOf("\\") !== -1) {
      return null;
    }
    const parts = trimmed.split("/");
    if (parts.length !== 2) {
      return null;
    }
    const owner = parts[0];
    const repo = parts[1];
    if (!OWNER_RE.test(owner) || !REPO_RE.test(repo)) {
      return null;
    }
    if (repo === "." || repo === ".." || repo.indexOf("..") !== -1 || repo.startsWith("-") || repo.endsWith(".git")) {
      return null;
    }
    return { owner: owner, repo: repo, slug: owner + "/" + repo };
  }

  function bindCopyButtons(root) {
    const buttons = (root || document).querySelectorAll("[data-copy]");
    buttons.forEach(function (btn) {
      if (btn.dataset.copyBound === "1") {
        return;
      }
      btn.dataset.copyBound = "1";
      btn.addEventListener("click", function () {
        const text = btn.getAttribute("data-copy") || "";
        if (!text) {
          return;
        }
        const markCopied = function () {
          const prev = btn.textContent;
          btn.textContent = "Copied";
          btn.classList.add("copied");
          window.setTimeout(function () {
            btn.textContent = prev;
            btn.classList.remove("copied");
          }, 1500);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(text).then(markCopied).catch(function () {});
        }
      });
    });
  }

  function getConfiguredApiOrigins() {
    const origins = [];
    const addOrigin = function (candidate) {
      const text = String(candidate || "").trim();
      if (!text) {
        return;
      }
      try {
        const parsed = new URL(text);
        if ((parsed.protocol === "https:" || parsed.protocol === "http:") && !parsed.username && !parsed.password && !parsed.search && !parsed.hash) {
          if (origins.indexOf(parsed.origin) === -1) {
            origins.push(parsed.origin);
          }
        }
      } catch (_err) {
        // Ignore malformed meta entries.
      }
    };

    const meta = document.querySelector('meta[name="wisemem-api-origins"]');
    if (meta) {
      const content = meta.getAttribute("content") || "";
      content.split(/[\s,]+/).forEach(addOrigin);
    }
    if (origins.length === 0) {
      addOrigin("https://api.wisemem.ai");
    }
    if (window.location && (window.location.protocol === "https:" || window.location.protocol === "http:") && window.location.origin) {
      addOrigin(window.location.origin);
    }
    return origins;
  }

  function validateAllowedApiBase(raw) {
    const trimmed = String(raw || "").trim();
    if (!trimmed) {
      return { ok: true, base: "" };
    }
    let parsed;
    try {
      parsed = new URL(trimmed);
    } catch (_err) {
      return {
        ok: false,
        error: "Invalid Cloud API URL. Enter https://api.wisemem.ai or leave blank for local preview."
      };
    }
    if ((parsed.protocol !== "https:" && parsed.protocol !== "http:") || parsed.username || parsed.password || parsed.search || parsed.hash) {
      return {
        ok: false,
        error: "Cloud API URL must be a clean origin URL without credentials, query parameters, or fragments."
      };
    }
    const allowedOrigins = getConfiguredApiOrigins();
    if (allowedOrigins.indexOf(parsed.origin) === -1) {
      return {
        ok: false,
        error:
          "Blocked origin (" + parsed.origin + "): only origins in <meta name=\"wisemem-api-origins\"> (" +
          allowedOrigins.join(", ") + ") are allowed here. " +
          "For self-hosted Wise Memory Cloud on another origin, update all three: " +
          "(1) connect-src in site/_headers, " +
          "(2) <meta name=\"wisemem-api-origins\"> in site/index.html, and " +
          "(3) GRADER_ALLOWED_ORIGINS on the wisemem-saas backend."
      };
    }
    const cleanPath = parsed.pathname.replace(/\/+$/, "");
    return { ok: true, base: parsed.origin + cleanPath };
  }

  function resolveBadgeUrl(apiBase, rawBadgeUrl) {
    if (!apiBase || !rawBadgeUrl) {
      return "";
    }
    try {
      const resolved = new URL(String(rawBadgeUrl), apiBase + "/");
      if (resolved.origin !== new URL(apiBase).origin) {
        return "";
      }
      return resolved.href;
    } catch (_err) {
      return "";
    }
  }

  function renderLocalCmdRow(fullName) {
    const localCmd =
      "tmp=$(mktemp -d) && gh repo clone " + fullName + ' "$tmp/repo" && cd "$tmp/repo" && uvx wisemem scan && uvx --from wisemem wisemem-agent prune';
    return el("div", { className: "cmd-row" }, [
      el("div", { className: "cmd-meta" }, [
        el("span", {
          className: "cmd-label",
          textContent: "Run locally (clones into a temporary directory; wisemem scan & wisemem-agent prune are read-only)"
        }),
        el("span", { className: "cmd-text" }, [
          el("span", { className: "cmd-prompt", textContent: "$" }),
          localCmd
        ])
      ]),
      el("button", { type: "button", className: "btn-copy", "data-copy": localCmd, textContent: "Copy" })
    ]);
  }

  function renderGraderResult(container, data, isLive) {
    container.textContent = "";

    const gradeClass = "grade-pill grade-" + (data.grade || "C");
    const scorePrefix = typeof data.score === "number" ? "Heuristic score " + data.score + "/100 · " : "";
    const isShallow = data.scan_mode === "github_api_shallow";
    const liveSubtitle = isShallow
      ? "Live GitHub API shallow scan" + (data.cached ? " (cached)" : "") + (data.partial ? " · partial coverage" : "")
      : "Live Wise Memory Cloud scan" + (data.cached ? " (cached)" : "");
    const headerLeft = el("div", { className: "grade-head-left" }, [
      el("div", { className: gradeClass, textContent: data.grade || "?" }),
      el("div", null, [
        el("div", { className: "grade-repo-name", textContent: data.full_name }),
        el("div", {
          className: "grade-sub",
          textContent: scorePrefix + (
            isLive
              ? liveSubtitle
              : (data.note || "Local-first command preview (configure Cloud API endpoint for live public scans)")
          )
        })
      ])
    ]);

    const runnerText = (data.runners && data.runners.length) ? data.runners.join(", ") : "auto-detected on clone";
    const headerRight = el("span", {
      className: isLive ? (data.partial ? "badge badge-amber" : "badge badge-emerald") : "badge badge-amber",
      textContent: isLive
        ? (isShallow ? "Shallow API Grade" : "Heuristic Cloud Grade")
        : (data.commits_scanned ? "Verified Benchmark Sample" : "Run Locally in 2s")
    });

    const banner = el("div", { className: "grade-banner" }, [headerLeft, headerRight]);
    container.appendChild(banner);

    if (typeof data.commits_scanned === "number" && (data.commits_scanned > 0 || isLive)) {
      const stats = el("div", { className: "mini-stats" }, [
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.reverts || 0) }),
          el("div", { className: "mini-stat-lbl", textContent: "Revert commits" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.fixes || 0) }),
          el("div", { className: "mini-stat-lbl", textContent: "Fix / regression commits" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.model_prompt_commits || 0) }),
          el("div", { className: "mini-stat-lbl", textContent: "Model / prompt churn" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: runnerText }),
          el("div", { className: "mini-stat-lbl", textContent: "Detected test runners" })
        ])
      ]);
      container.appendChild(stats);

      if (isLive) {
        const scopeParts = ["Commits scanned: " + String(data.commits_scanned)];
        if (typeof data.files_inspected_commits === "number") {
          scopeParts.push("File-detail commits inspected: " + String(data.files_inspected_commits));
        }
        if (data.scan_mode) {
          scopeParts.push("Mode: " + String(data.scan_mode));
        }
        if (data.head_sha) {
          scopeParts.push("HEAD: " + String(data.head_sha).slice(0, 12));
        }
        container.appendChild(el("p", { className: "scan-scope-line", textContent: scopeParts.join(" · ") }));
      }

      if (data.top_hotspot) {
        container.appendChild(
          el("p", { className: "hotspot-line" }, [
            el("strong", { textContent: "#1 Hotspot flagged: " }),
            el("code", { textContent: data.top_hotspot })
          ])
        );
      }
    }

    if (Array.isArray(data.warnings) && data.warnings.length > 0) {
      const warnList = el("ul", { className: "scan-warnings" }, data.warnings.map(function (w) {
        return el("li", { textContent: String(w) });
      }));
      container.appendChild(warnList);
    }

    if (isLive && data.badge_href) {
      const previewSrc = data.head_sha
        ? data.badge_href + "?v=" + encodeURIComponent(String(data.head_sha).slice(0, 12))
        : data.badge_href;
      const badgeMd = "[![Wise Memory](" + data.badge_href + ")](https://wisemem.ai/#grader)";
      const badgeRow = el("div", { className: "badge-preview-row" }, [
        el("div", { className: "badge-preview-left" }, [
          el("strong", { textContent: "README Badge:" }),
          el("img", {
            className: "badge-preview-img",
            src: previewSrc,
            alt: "Wise Memory Grade " + (data.grade || "?") + " for " + data.full_name
          })
        ]),
        el("button", { type: "button", className: "btn-copy", "data-copy": badgeMd, textContent: "Copy Badge Markdown" })
      ]);
      container.appendChild(badgeRow);
    }

    container.appendChild(renderLocalCmdRow(data.full_name));

    container.appendChild(
      el("p", {
        className: "disclaimer",
        textContent:
          data.heuristic_disclaimer ||
          "Heuristic git-history readiness grade (not a measured test evaluation). Git history signals highlight revert and repeat-fix hotspots before you record baseline vs. candidate test runs."
      })
    );

    bindCopyButtons(container);
  }

  function initGrader() {
    const form = document.getElementById("grader-form");
    const repoInput = document.getElementById("grader-repo-input");
    const apiInput = document.getElementById("grader-api-input");
    const output = document.getElementById("grader-output");
    if (!form || !repoInput || !output) {
      return;
    }

    let activeController = null;
    let requestSeq = 0;

    function cancelInFlight() {
      requestSeq += 1;
      if (activeController) {
        try {
          activeController.abort();
        } catch (_err) {
          // Ignore abort errors on older browsers.
        }
        activeController = null;
      }
      return requestSeq;
    }

    function renderLocalSample(slugRaw) {
      cancelInFlight();
      const parsed = validateSlug(slugRaw);
      if (!parsed) {
        output.textContent = "";
        output.appendChild(
          el("div", {
            className: "error-box",
            textContent: "Enter a valid GitHub slug like owner/repo (no URLs, whitespace, '..', leading '-', or '.git' suffix)."
          })
        );
        return;
      }
      const key = parsed.slug.toLowerCase();
      if (VERIFIED_SAMPLES[key]) {
        renderGraderResult(output, VERIFIED_SAMPLES[key], false);
      } else {
        renderGraderResult(output, {
          full_name: parsed.slug,
          grade: "?",
          commits_scanned: 0,
          runners: [],
          note: "No Cloud API configured — run the read-only local scan command below or enter https://api.wisemem.ai."
        }, false);
      }
    }

    function renderLiveError(slug, message) {
      output.textContent = "";
      output.appendChild(el("div", { className: "error-box", textContent: message }));
      output.appendChild(renderLocalCmdRow(slug));
      bindCopyButtons(output);
    }

    function runLiveOrLocalSubmit(slugRaw) {
      const seq = cancelInFlight();
      const parsed = validateSlug(slugRaw);
      if (!parsed) {
        output.textContent = "";
        output.appendChild(
          el("div", {
            className: "error-box",
            textContent: "Enter a valid GitHub slug like owner/repo (no URLs, whitespace, '..', leading '-', or '.git' suffix)."
          })
        );
        return;
      }

      const apiCheck = validateAllowedApiBase(apiInput ? apiInput.value : "");
      if (!apiCheck.ok) {
        output.textContent = "";
        output.appendChild(
          el("div", {
            className: "error-box",
            textContent: apiCheck.error
          })
        );
        return;
      }
      const apiBase = apiCheck.base;
      if (!apiBase) {
        renderLocalSample(parsed.slug);
        return;
      }

      const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
      activeController = controller;
      output.textContent = "Scanning " + parsed.slug + " via " + apiBase + "...";

      const fetchOpts = {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ owner: parsed.owner, repo: parsed.repo })
      };
      if (controller) {
        fetchOpts.signal = controller.signal;
      }

      window.fetch(apiBase + "/api/scan", fetchOpts)
        .then(function (resp) {
          return resp.text().then(function (text) {
            let body = null;
            let parseError = "";
            if (!text || !text.trim()) {
              parseError = "Empty response body (HTTP " + resp.status + ").";
            } else {
              try {
                body = JSON.parse(text);
              } catch (_parseErr) {
                parseError = "Unexpected non-JSON response (HTTP " + resp.status + ").";
              }
            }
            if (!parseError && (!body || typeof body !== "object" || Array.isArray(body))) {
              parseError = "Unexpected JSON payload shape (HTTP " + resp.status + ").";
            }
            return { ok: resp.ok, status: resp.status, body: body, parseError: parseError };
          });
        })
        .then(function (res) {
          if (seq !== requestSeq) {
            return;
          }
          activeController = null;
          if (res.parseError) {
            renderLiveError(parsed.slug, "API error (" + res.status + "): " + res.parseError);
            return;
          }
          if (!res.ok) {
            renderLiveError(
              parsed.slug,
              "API error (" + res.status + "): " + (res.body.detail || res.body.error || "scan failed")
            );
            return;
          }
          const VALID_GRADES = ["A", "B", "C", "D", "F"];
          const isNonNegFinite = function (v) {
            return typeof v === "number" && Number.isFinite(v) && v >= 0;
          };
          const scanObj = res.body.scan;
          const hasValidShape =
            VALID_GRADES.indexOf(res.body.agent_readiness_grade) !== -1 &&
            scanObj &&
            typeof scanObj === "object" &&
            !Array.isArray(scanObj) &&
            scanObj.window &&
            typeof scanObj.window === "object" &&
            isNonNegFinite(scanObj.window.commits_scanned) &&
            scanObj.counts &&
            typeof scanObj.counts === "object" &&
            isNonNegFinite(scanObj.counts.revert_commits) &&
            isNonNegFinite(scanObj.counts.fix_commits) &&
            isNonNegFinite(scanObj.counts.model_or_prompt_commits) &&
            Array.isArray(scanObj.detected_runners) &&
            Array.isArray(scanObj.hotspots);
          if (!hasValidShape) {
            renderLiveError(
              parsed.slug,
              "API error (" + res.status + "): malformed scan report returned by server."
            );
            return;
          }
          const scan = scanObj;
          const counts = scan.counts;
          const win = scan.window;
          const hotspots = scan.hotspots;
          const badgeHref = resolveBadgeUrl(apiBase, res.body.badge_url);
          renderGraderResult(output, {
            full_name: res.body.full_name || parsed.slug,
            grade: res.body.agent_readiness_grade,
            score: typeof res.body.heuristic_score === "number" ? res.body.heuristic_score : undefined,
            heuristic_disclaimer: res.body.heuristic_disclaimer || "",
            cached: Boolean(res.body.cached),
            head_sha: res.body.head_sha || "",
            commits_scanned: win.commits_scanned,
            files_inspected_commits: typeof win.files_inspected_commits === "number" ? win.files_inspected_commits : undefined,
            scan_mode: win.scan_mode || "",
            partial: Boolean(win.partial || scan.partial),
            warnings: Array.isArray(scan.warnings) ? scan.warnings : (Array.isArray(win.warnings) ? win.warnings : []),
            reverts: counts.revert_commits,
            fixes: counts.fix_commits,
            model_prompt_commits: counts.model_or_prompt_commits,
            runners: scan.detected_runners,
            top_hotspot: hotspots.length && hotspots[0] && hotspots[0].file ? hotspots[0].file : "",
            badge_href: badgeHref
          }, true);
        })
        .catch(function (err) {
          if (seq !== requestSeq || (err && err.name === "AbortError")) {
            return;
          }
          activeController = null;
          renderLiveError(
            parsed.slug,
            "Could not reach Cloud API (" + String(err) + "). Clear the API URL for offline preview, or run locally below."
          );
        });
    }

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      runLiveOrLocalSubmit(repoInput.value);
    });

    document.querySelectorAll("[data-preset-repo]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const slug = btn.getAttribute("data-preset-repo") || "";
        repoInput.value = slug;
        renderLocalSample(slug);
      });
    });

    // Render verified local Pydantic snapshot on startup (ZERO API calls on page load).
    renderLocalSample("pydantic/pydantic");
  }

  function initWorkbench() {
    const modelSelect = document.getElementById("wb-target-model");
    const listEl = document.getElementById("wb-list");
    const summaryEl = document.getElementById("wb-summary");
    if (!modelSelect || !listEl || !summaryEl) {
      return;
    }

    function render() {
      const targetModel = modelSelect.value;
      listEl.textContent = "";

      let reverifiedCount = 0;
      let needsCount = 0;
      let ackCount = 0;

      WORKBENCH_ITEMS.forEach(function (item) {
        const isReverified = item.reverified_models.indexOf(targetModel) !== -1;
        if (isReverified) {
          reverifiedCount += 1;
        } else {
          needsCount += 1;
        }
        if (item.review_status === "acknowledged") {
          ackCount += 1;
        }

        const evidenceBadge = isReverified
          ? el("span", {
              className: "badge badge-emerald",
              textContent: "Test-Measured: reverified (" + item.reverified_by[targetModel] + ")"
            })
          : el("span", {
              className: "badge badge-amber",
              textContent: "Test-Measured: NOT reverified"
            });

        const reviewBadge = el("span", {
          className: "badge badge-slate",
          textContent: "Human Review: " + item.review_status
        });

        const head = el("div", { className: "wb-item-head" }, [
          el("div", { className: "wb-item-meta" }, [
            el("code", { textContent: item.id }),
            el("span", { className: "badge badge-slate", textContent: item.repo }),
            el("span", {
              className: "wb-model-arrow",
              textContent: item.recorded_model + " -> " + targetModel
            })
          ]),
          el("div", { className: "wb-item-meta" }, [evidenceBadge, reviewBadge])
        ]);

        const desc = el("div", { className: "wb-desc", textContent: item.what });
        const meta = el("div", { className: "wb-meta" }, [
          "Files: ",
          el("code", { textContent: item.files.join(", ") }),
          " · Fixed cases: ",
          el("code", { textContent: item.fixed_cases.join(", ") })
        ]);

        const cmd =
          "wisemem predict --problem " + item.problem +
          ' --what "Re-verify under ' + targetModel + '" ' +
          item.files.map(function (f) { return "--file " + f; }).join(" ") + " " +
          item.fixed_cases.map(function (c) { return "--predict " + c; }).join(" ");

        const actions = el("div", { className: "wb-actions" });
        ["pending_review", "acknowledged", "archived"].forEach(function (status) {
          const b = el("button", {
            type: "button",
            className: "triage-btn" + (item.review_status === status ? " active" : ""),
            textContent: "Mark " + status
          });
          b.addEventListener("click", function () {
            item.review_status = status;
            render();
          });
          actions.appendChild(b);
        });

        actions.appendChild(
          el("button", {
            type: "button",
            className: "btn-copy",
            "data-copy": cmd,
            textContent: "Copy re-verify command"
          })
        );

        const card = el("article", { className: "wb-item" }, [head, desc, meta, actions]);
        listEl.appendChild(card);
      });

      summaryEl.textContent =
        "Target " + targetModel + ": " +
        reverifiedCount + " test-measured reverified · " +
        needsCount + " need test re-verification · " +
        ackCount + " manually acknowledged (manual triage never marks an item reverified).";

      bindCopyButtons(listEl);
    }

    modelSelect.addEventListener("change", render);
    render();
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindCopyButtons(document);
    initGrader();
    initWorkbench();
  });
})();
