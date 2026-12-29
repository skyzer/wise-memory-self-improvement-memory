/**
 * Strict input validation, bounded UTF-8 body streaming, and hardened JSON parsing.
 *
 * Parity reference:
 * - cloud/wisemem_saas/grader.py (validate_owner_repo, parse_repo_slug)
 * - cloud/wisemem_saas/http_utils.py (read_bounded_body)
 * - cloud/wisemem_saas/queries.py (strict_json_loads)
 */

export const OWNER_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
export const REPO_RE = /^[A-Za-z0-9._-]{1,100}$/;
export const SHA_RE = /^[0-9a-f]{40}$/;
export const BRANCH_RE = /^[A-Za-z0-9._/-]{1,120}$/;

export const MAX_SCAN_REQUEST_BYTES = 16 * 1024;
export const MAX_JSON_DEPTH = 32;

const CONTROL_OR_SPACE_RE = /[\u0000-\u001f\u0085\s]/;
const CONTENT_LENGTH_INT_RE = /^\s*[+-]?\d+\s*$/;
const JSON_NUMBER_RE = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/;
const HEX4_RE = /^[0-9a-fA-F]{4}$/;

export class HttpError extends Error {
  /**
   * @param {number} status
   * @param {string} detail
   * @param {{ headers?: Record<string, string>, code?: string }} [options]
   */
  constructor(status, detail, options = {}) {
    super(detail);
    this.name = "HttpError";
    this.status = status;
    this.detail = detail;
    this.headers = options.headers || {};
    this.code = options.code || "";
  }
}

/**
 * Strictly validate GitHub owner and repository identifiers against SSRF & argument injection.
 * Matches cloud/wisemem_saas/grader.py:validate_owner_repo exactly.
 *
 * @param {unknown} owner
 * @param {unknown} repo
 * @returns {{ owner: string, repo: string }}
 */
export function validateOwnerRepo(owner, repo) {
  if (typeof owner !== "string" || typeof repo !== "string") {
    throw new HttpError(400, "owner and repo must be strings");
  }
  if (CONTROL_OR_SPACE_RE.test(owner) || CONTROL_OR_SPACE_RE.test(repo)) {
    throw new HttpError(
      400,
      "owner and repo must not contain whitespace or control characters",
    );
  }
  if (!OWNER_RE.test(owner)) {
    throw new HttpError(400, "invalid GitHub owner identifier");
  }
  if (
    !REPO_RE.test(repo) ||
    repo === "." ||
    repo === ".." ||
    repo.includes("..") ||
    repo.startsWith("-") ||
    repo.endsWith(".git")
  ) {
    throw new HttpError(400, "invalid GitHub repository identifier");
  }
  return { owner, repo };
}

/**
 * Parse a strict "owner/repo" slug, rejecting URLs, credentials, backslashes, and extra segments.
 * Matches cloud/wisemem_saas/grader.py:parse_repo_slug exactly.
 *
 * @param {unknown} slug
 * @returns {{ owner: string, repo: string }}
 */
export function parseRepoSlug(slug) {
  if (
    typeof slug !== "string" ||
    slug.includes("://") ||
    slug.includes("@") ||
    slug.includes("\\")
  ) {
    throw new HttpError(400, "provide a GitHub 'owner/repo' slug, not a URL");
  }
  const parts = slug.split("/");
  if (parts.length !== 2) {
    throw new HttpError(400, "repo must be formatted strictly as 'owner/repo'");
  }
  return validateOwnerRepo(parts[0], parts[1]);
}

/**
 * Validate a GitHub default branch name.
 *
 * @param {unknown} branch
 * @returns {boolean}
 */
export function isValidBranchName(branch) {
  return (
    typeof branch === "string" &&
    BRANCH_RE.test(branch) &&
    !branch.startsWith("-") &&
    !branch.includes("..")
  );
}

/**
 * Decode a single URL path segment, throwing HttpError(400) on malformed percent-encoding.
 *
 * @param {string} segment
 * @returns {string}
 */
export function safeDecodePathSegment(segment) {
  try {
    return decodeURIComponent(segment);
  } catch {
    throw new HttpError(400, "malformed percent-encoding in repository path");
  }
}

/**
 * Read a Request body incrementally as strict UTF-8, enforcing a hard byte limit even when
 * Content-Length is missing, chunked, or falsely under-declared.
 *
 * @param {Request} request
 * @param {number} [maxBytes]
 * @returns {Promise<string>}
 */
export async function readBoundedUtf8(request, maxBytes = MAX_SCAN_REQUEST_BYTES) {
  const clRaw = request.headers.get("content-length");
  if (clRaw !== null) {
    if (!CONTENT_LENGTH_INT_RE.test(clRaw)) {
      throw new HttpError(400, "invalid Content-Length header");
    }
    const declared = Number(clRaw.trim());
    if (!Number.isSafeInteger(declared) || declared < 0 || declared > maxBytes) {
      throw new HttpError(413, `request body exceeds ${maxBytes} bytes`);
    }
  }

  if (!request.body) {
    return "";
  }

  const reader = request.body.getReader();
  /** @type {Uint8Array[]} */
  const chunks = [];
  let total = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        break;
      }
      if (!value || value.byteLength === 0) {
        continue;
      }
      total += value.byteLength;
      if (total > maxBytes) {
        await reader.cancel().catch(() => {});
        throw new HttpError(413, `request body exceeds ${maxBytes} bytes`);
      }
      chunks.push(value);
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Ignore if stream already closed/cancelled.
    }
  }

  const combined = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    combined.set(chunk, offset);
    offset += chunk.byteLength;
  }

  if (
    combined.byteLength >= 3 &&
    combined[0] === 0xef &&
    combined[1] === 0xbb &&
    combined[2] === 0xbf
  ) {
    throw new HttpError(400, "invalid JSON: unexpected UTF-8 BOM");
  }

  try {
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(combined);
  } catch {
    throw new HttpError(400, "invalid JSON: request body is not valid UTF-8");
  }
}

/**
 * Verify a JS string contains no unpaired UTF-16 surrogates.
 *
 * @param {string} str
 */
function assertNoLoneSurrogates(str) {
  for (let i = 0; i < str.length; i += 1) {
    const code = str.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      if (i + 1 >= str.length) {
        throw new HttpError(400, "invalid JSON: JSON string contains lone UTF-16 surrogate");
      }
      const next = str.charCodeAt(i + 1);
      if (next < 0xdc00 || next > 0xdfff) {
        throw new HttpError(400, "invalid JSON: JSON string contains lone UTF-16 surrogate");
      }
      i += 1;
    } else if (code >= 0xdc00 && code <= 0xdfff) {
      throw new HttpError(400, "invalid JSON: JSON string contains lone UTF-16 surrogate");
    }
  }
}

/**
 * RFC 8259 strict JSON parser rejecting:
 * - duplicate object keys (even via \uXXXX escapes or __proto__)
 * - non-finite numbers (e.g. 1e500, NaN, Infinity)
 * - lone UTF-16 surrogates (raw or escaped)
 * - nesting depth exceeding maxDepth
 *
 * @param {string} raw
 * @param {number} [maxDepth]
 * @returns {any}
 */
export function strictJsonParse(raw, maxDepth = MAX_JSON_DEPTH) {
  if (typeof raw !== "string") {
    throw new HttpError(400, "invalid JSON: expected text input");
  }
  if (raw.charCodeAt(0) === 0xfeff) {
    throw new HttpError(400, "invalid JSON: unexpected UTF-8 BOM");
  }
  const len = raw.length;
  let pos = 0;

  function skipWs() {
    while (pos < len) {
      const ch = raw.charCodeAt(pos);
      if (ch === 0x20 || ch === 0x09 || ch === 0x0a || ch === 0x0d) {
        pos += 1;
      } else {
        break;
      }
    }
  }

  function parseString() {
    if (raw.charCodeAt(pos) !== 0x22) {
      throw new HttpError(400, "invalid JSON: expected string");
    }
    pos += 1;
    let out = "";
    let segmentStart = pos;

    while (pos < len) {
      const ch = raw.charCodeAt(pos);
      if (ch === 0x22) {
        out += raw.slice(segmentStart, pos);
        pos += 1;
        assertNoLoneSurrogates(out);
        return out;
      }
      if (ch < 0x20) {
        throw new HttpError(400, "invalid JSON: unescaped control character in string");
      }
      if (ch === 0x5c) {
        out += raw.slice(segmentStart, pos);
        pos += 1;
        if (pos >= len) {
          throw new HttpError(400, "invalid JSON: unterminated escape sequence");
        }
        const esc = raw.charAt(pos);
        pos += 1;
        switch (esc) {
          case '"':
            out += '"';
            break;
          case "\\":
            out += "\\";
            break;
          case "/":
            out += "/";
            break;
          case "b":
            out += "\b";
            break;
          case "f":
            out += "\f";
            break;
          case "n":
            out += "\n";
            break;
          case "r":
            out += "\r";
            break;
          case "t":
            out += "\t";
            break;
          case "u": {
            const hex = raw.slice(pos, pos + 4);
            if (hex.length !== 4 || !HEX4_RE.test(hex)) {
              throw new HttpError(400, "invalid JSON: invalid unicode escape");
            }
            pos += 4;
            out += String.fromCharCode(parseInt(hex, 16));
            break;
          }
          default:
            throw new HttpError(400, `invalid JSON: invalid escape character '\\${esc}'`);
        }
        segmentStart = pos;
        continue;
      }
      pos += 1;
    }

    throw new HttpError(400, "invalid JSON: unterminated string");
  }

  function parseNumber() {
    const match = JSON_NUMBER_RE.exec(raw.slice(pos));
    if (!match) {
      throw new HttpError(400, "invalid JSON: malformed number");
    }
    const token = match[0];
    pos += token.length;
    const val = Number(token);
    if (!Number.isFinite(val)) {
      throw new HttpError(400, `invalid JSON: non-finite JSON number: ${token}`);
    }
    return val;
  }

  function parseObject(depth) {
    if (depth > maxDepth) {
      throw new HttpError(400, `invalid JSON: nesting depth exceeds maximum (${maxDepth})`);
    }
    pos += 1; // '{'
    skipWs();
    /** @type {Record<string, any>} */
    const obj = {};
    if (pos < len && raw.charCodeAt(pos) === 0x7d) {
      pos += 1;
      return obj;
    }

    const seenKeys = new Set();
    while (true) {
      skipWs();
      if (pos >= len || raw.charCodeAt(pos) !== 0x22) {
        throw new HttpError(400, "invalid JSON: expected object key string");
      }
      const key = parseString();
      if (seenKeys.has(key)) {
        throw new HttpError(400, `invalid JSON: duplicate JSON key: ${JSON.stringify(key)}`);
      }
      seenKeys.add(key);

      skipWs();
      if (pos >= len || raw.charCodeAt(pos) !== 0x3a) {
        throw new HttpError(400, "invalid JSON: expected ':' after object key");
      }
      pos += 1;

      const value = parseValue(depth);
      Object.defineProperty(obj, key, {
        value,
        enumerable: true,
        writable: true,
        configurable: true,
      });

      skipWs();
      if (pos >= len) {
        throw new HttpError(400, "invalid JSON: unterminated object");
      }
      const sep = raw.charCodeAt(pos);
      if (sep === 0x7d) {
        pos += 1;
        return obj;
      }
      if (sep === 0x2c) {
        pos += 1;
        continue;
      }
      throw new HttpError(400, "invalid JSON: expected ',' or '}' in object");
    }
  }

  function parseArray(depth) {
    if (depth > maxDepth) {
      throw new HttpError(400, `invalid JSON: nesting depth exceeds maximum (${maxDepth})`);
    }
    pos += 1; // '['
    skipWs();
    /** @type {any[]} */
    const arr = [];
    if (pos < len && raw.charCodeAt(pos) === 0x5d) {
      pos += 1;
      return arr;
    }

    while (true) {
      arr.push(parseValue(depth));
      skipWs();
      if (pos >= len) {
        throw new HttpError(400, "invalid JSON: unterminated array");
      }
      const sep = raw.charCodeAt(pos);
      if (sep === 0x5d) {
        pos += 1;
        return arr;
      }
      if (sep === 0x2c) {
        pos += 1;
        continue;
      }
      throw new HttpError(400, "invalid JSON: expected ',' or ']' in array");
    }
  }

  function parseValue(depth) {
    skipWs();
    if (pos >= len) {
      throw new HttpError(400, "invalid JSON: unexpected end of input");
    }
    const ch = raw.charCodeAt(pos);
    if (ch === 0x7b) {
      return parseObject(depth + 1);
    }
    if (ch === 0x5b) {
      return parseArray(depth + 1);
    }
    if (ch === 0x22) {
      return parseString();
    }
    if (ch === 0x2d || (ch >= 0x30 && ch <= 0x39)) {
      return parseNumber();
    }
    if (raw.startsWith("true", pos)) {
      pos += 4;
      return true;
    }
    if (raw.startsWith("false", pos)) {
      pos += 5;
      return false;
    }
    if (raw.startsWith("null", pos)) {
      pos += 4;
      return null;
    }
    throw new HttpError(400, `invalid JSON: unexpected token at position ${pos}`);
  }

  const parsed = parseValue(0);
  skipWs();
  if (pos !== len) {
    throw new HttpError(400, `invalid JSON: unexpected trailing content at position ${pos}`);
  }
  return parsed;
}
