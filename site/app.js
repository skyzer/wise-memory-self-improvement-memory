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

  function renderGraderResult(container, data, isLive) {
    container.textContent = "";

    const gradeClass = "grade-pill grade-" + (data.grade || "C");
    const scorePrefix = typeof data.score === "number" ? "Heuristic score " + data.score + "/100 · " : "";
    const headerLeft = el("div", { className: "grade-head-left" }, [
      el("div", { className: gradeClass, textContent: data.grade || "?" }),
      el("div", null, [
        el("div", { className: "grade-repo-name", textContent: data.full_name }),
        el("div", {
          className: "grade-sub",
          textContent: scorePrefix + (
            isLive
              ? "Live Wise Memory Cloud scan"
              : (data.note || "Local-first command preview (configure Cloud API endpoint for live public scans)")
          )
        })
      ])
    ]);

    const runnerText = (data.runners && data.runners.length) ? data.runners.join(", ") : "auto-detected on clone";
    const headerRight = el("span", {
      className: isLive ? "badge badge-emerald" : "badge badge-amber",
      textContent: isLive ? "Heuristic Cloud Grade" : (data.commits_scanned ? "Verified Benchmark Sample" : "Run Locally in 2s")
    });

    const banner = el("div", { className: "grade-banner" }, [headerLeft, headerRight]);
    container.appendChild(banner);

    if (data.commits_scanned) {
      const stats = el("div", { className: "mini-stats" }, [
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.reverts) }),
          el("div", { className: "mini-stat-lbl", textContent: "Revert commits" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.fixes) }),
          el("div", { className: "mini-stat-lbl", textContent: "Fix / regression commits" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: String(data.model_prompt_commits) }),
          el("div", { className: "mini-stat-lbl", textContent: "Model / prompt churn" })
        ]),
        el("div", { className: "mini-stat" }, [
          el("div", { className: "mini-stat-val", textContent: runnerText }),
          el("div", { className: "mini-stat-lbl", textContent: "Detected test runners" })
        ])
      ]);
      container.appendChild(stats);

      if (data.top_hotspot) {
        container.appendChild(
          el("p", { className: "hotspot-line" }, [
            el("strong", { textContent: "#1 Hotspot flagged: " }),
            el("code", { textContent: data.top_hotspot })
          ])
        );
      }
    }

    const localCmd =
      "tmp=$(mktemp -d) && gh repo clone " + data.full_name + ' "$tmp/repo" && cd "$tmp/repo" && uvx wisemem scan && uvx --from wisemem wisemem-agent prune';
    const cmdRow = el("div", { className: "cmd-row" }, [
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
    container.appendChild(cmdRow);

    container.appendChild(
      el("p", {
        className: "disclaimer",
        textContent:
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

    function runScan(slugRaw) {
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
      if (apiBase) {
        output.textContent = "Scanning " + parsed.slug + " via " + apiBase + "...";
        window.fetch(apiBase + "/api/scan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ owner: parsed.owner, repo: parsed.repo })
        })
          .then(function (resp) {
            return resp.json().then(function (body) {
              return { ok: resp.ok, status: resp.status, body: body };
            });
          })
          .then(function (res) {
            if (!res.ok) {
              output.textContent = "";
              output.appendChild(
                el("div", {
                  className: "error-box",
                  textContent: "API error (" + res.status + "): " + (res.body.detail || res.body.error || "scan failed")
                })
              );
              return;
            }
            const scan = res.body.scan || {};
            const counts = scan.counts || {};
            const hotspots = scan.hotspots || [];
            renderGraderResult(output, {
              full_name: res.body.full_name || parsed.slug,
              grade: res.body.agent_readiness_grade || "?",
              score: typeof res.body.heuristic_score === "number" ? res.body.heuristic_score : undefined,
              commits_scanned: (scan.window && scan.window.commits_scanned) || 0,
              reverts: counts.revert_commits || 0,
              fixes: counts.fix_commits || 0,
              model_prompt_commits: counts.model_or_prompt_commits || 0,
              runners: scan.detected_runners || [],
              top_hotspot: hotspots.length ? hotspots[0].file : ""
            }, true);
          })
          .catch(function (err) {
            output.textContent = "";
            output.appendChild(
              el("div", {
                className: "error-box",
                textContent: "Could not reach Cloud API (" + String(err) + "). Clear the API URL to preview local CLI commands."
              })
            );
          });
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
          note: "No Cloud API configured — run the read-only local scan command below or enter a Cloud API endpoint."
        }, false);
      }
    }

    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      runScan(repoInput.value);
    });

    document.querySelectorAll("[data-preset-repo]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const slug = btn.getAttribute("data-preset-repo") || "";
        repoInput.value = slug;
        runScan(slug);
      });
    });

    // Render verified Pydantic snapshot by default.
    runScan("pydantic/pydantic");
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
