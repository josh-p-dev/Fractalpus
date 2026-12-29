import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const MAX_SAFE_UINT = 9007199254740991n;
const SLUG_RE = /^[a-z0-9_-]{1,64}$/;
const UINT_TOKEN_RE = /^(?:0|[1-9][0-9]*)$/;

const VALID_SOURCES = new Set(['sim', 'qt', 'win_fixture']);
const VALID_KINDS = new Set([
  'observe',
  'approve',
  'dispatch',
  'verify',
  'block',
  'yield',
  'transfer',
]);

const TRACE_KEYS = [
  'v',
  'run',
  'seq',
  't_us',
  'source',
  'agent',
  'task',
  'seat',
  'epoch',
  'scene',
  'target',
  'branch',
  'approval',
  'kind',
  'ref',
  'reason',
];
const TRACE_KEY_SET = new Set(TRACE_KEYS);

const PREDICT_KEYS = ['v', 'run', 'observe', 'choices'];
const PREDICT_KEY_SET = new Set(PREDICT_KEYS);

const CHOICE_KEYS = ['branch', 'target', 'expect'];
const CHOICE_KEY_SET = new Set(CHOICE_KEYS);

const utf8FatalDecoder = new TextDecoder('utf-8', { fatal: true });

export function decodeStrictUtf8(input) {
  const bytes =
    input instanceof Uint8Array
      ? input
      : Buffer.isBuffer(input)
        ? input
        : null;
  if (bytes === null) {
    return { ok: false, reason: 'invalid_bytes', detail: 'Expected Buffer or Uint8Array' };
  }
  if (bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) {
    return { ok: false, reason: 'utf8_bom', detail: 'UTF-8 BOM is rejected' };
  }
  try {
    const text = utf8FatalDecoder.decode(bytes);
    return { ok: true, text };
  } catch (err) {
    return {
      ok: false,
      reason: 'utf8_invalid',
      detail: err instanceof Error ? err.message : String(err),
    };
  }
}

export function scanDuplicateJsonKeys(text) {
  let i = 0;
  const len = text.length;

  function skipWs() {
    while (i < len) {
      const ch = text.charCodeAt(i);
      if (ch === 0x20 || ch === 0x09 || ch === 0x0a || ch === 0x0d) {
        i += 1;
      } else {
        break;
      }
    }
  }

  function fail(reason, detail) {
    const err = new Error(`${reason}: ${detail} at offset ${i}`);
    err.reason = reason;
    err.detail = detail;
    throw err;
  }

  function parseString() {
    if (text.charCodeAt(i) !== 0x22) {
      fail('json_syntax', 'Expected string quote');
    }
    const start = i;
    i += 1;
    let out = '';
    while (i < len) {
      const ch = text.charCodeAt(i);
      if (ch === 0x22) {
        i += 1;
        return out;
      }
      if (ch < 0x20) {
        fail('json_syntax', 'Unescaped control character in string');
      }
      if (ch === 0x5c) {
        i += 1;
        if (i >= len) fail('json_syntax', 'Unterminated escape sequence');
        const esc = text.charCodeAt(i);
        switch (esc) {
          case 0x22: out += '"'; i += 1; break;
          case 0x5c: out += '\\'; i += 1; break;
          case 0x2f: out += '/'; i += 1; break;
          case 0x62: out += '\b'; i += 1; break;
          case 0x66: out += '\f'; i += 1; break;
          case 0x6e: out += '\n'; i += 1; break;
          case 0x72: out += '\r'; i += 1; break;
          case 0x74: out += '\t'; i += 1; break;
          case 0x75: {
            const hex = text.slice(i + 1, i + 5);
            if (!/^[0-9a-fA-F]{4}$/.test(hex)) {
              fail('json_syntax', 'Invalid \\u escape sequence');
            }
            out += String.fromCharCode(parseInt(hex, 16));
            i += 5;
            break;
          }
          default:
            fail('json_syntax', 'Invalid escape character');
        }
      } else {
        out += text[i];
        i += 1;
      }
    }
    fail('json_syntax', `Unterminated string starting at ${start}`);
  }

  function parseNumber() {
    const start = i;
    if (text[i] === '-') i += 1;
    if (i >= len) fail('json_syntax', 'Incomplete number');
    if (text[i] === '0') {
      i += 1;
    } else if (text[i] >= '1' && text[i] <= '9') {
      while (i < len && text[i] >= '0' && text[i] <= '9') i += 1;
    } else {
      fail('json_syntax', 'Invalid number literal');
    }
    if (i < len && text[i] === '.') {
      i += 1;
      if (i >= len || text[i] < '0' || text[i] > '9') {
        fail('json_syntax', 'Invalid fraction in number');
      }
      while (i < len && text[i] >= '0' && text[i] <= '9') i += 1;
    }
    if (i < len && (text[i] === 'e' || text[i] === 'E')) {
      i += 1;
      if (i < len && (text[i] === '+' || text[i] === '-')) i += 1;
      if (i >= len || text[i] < '0' || text[i] > '9') {
        fail('json_syntax', 'Invalid exponent in number');
      }
      while (i < len && text[i] >= '0' && text[i] <= '9') i += 1;
    }
    const token = text.slice(start, i);
    return { token, value: Number(token) };
  }

  function parseValue(numTokenMap, pathPrefix) {
    skipWs();
    if (i >= len) fail('json_syntax', 'Unexpected end of JSON input');
    const ch = text[i];
    if (ch === '{') {
      i += 1;
      const obj = Object.create(null);
      const seen = new Set();
      skipWs();
      if (i < len && text[i] === '}') {
        i += 1;
        return obj;
      }
      while (true) {
        skipWs();
        if (text[i] !== '"') fail('json_syntax', 'Expected object key string');
        const key = parseString();
        if (seen.has(key)) {
          fail('duplicate_json_key', `Duplicate key "${key}"`);
        }
        seen.add(key);
        skipWs();
        if (text[i] !== ':') fail('json_syntax', 'Expected colon after object key');
        i += 1;
        const childPath = pathPrefix ? `${pathPrefix}.${key}` : key;
        obj[key] = parseValue(numTokenMap, childPath);
        skipWs();
        if (text[i] === ',') {
          i += 1;
          continue;
        }
        if (text[i] === '}') {
          i += 1;
          return obj;
        }
        fail('json_syntax', 'Expected "," or "}" in object');
      }
    }
    if (ch === '[') {
      i += 1;
      const arr = [];
      skipWs();
      if (i < len && text[i] === ']') {
        i += 1;
        return arr;
      }
      let idx = 0;
      while (true) {
        const childPath = `${pathPrefix}[${idx}]`;
        arr.push(parseValue(numTokenMap, childPath));
        idx += 1;
        skipWs();
        if (text[i] === ',') {
          i += 1;
          continue;
        }
        if (text[i] === ']') {
          i += 1;
          return arr;
        }
        fail('json_syntax', 'Expected "," or "]" in array');
      }
    }
    if (ch === '"') {
      return parseString();
    }
    if (ch === '-' || (ch >= '0' && ch <= '9')) {
      const { token, value } = parseNumber();
      if (numTokenMap !== null) {
        numTokenMap.set(pathPrefix, token);
      }
      return value;
    }
    if (text.startsWith('true', i)) {
      i += 4;
      return true;
    }
    if (text.startsWith('false', i)) {
      i += 5;
      return false;
    }
    if (text.startsWith('null', i)) {
      i += 4;
      return null;
    }
    fail('json_syntax', `Unexpected token "${text[i]}"`);
  }

  try {
    const numberTokens = new Map();
    const value = parseValue(numberTokens, '');
    skipWs();
    if (i !== len) {
      fail('json_syntax', 'Trailing content after JSON value');
    }
    return { ok: true, value, numberTokens };
  } catch (err) {
    return {
      ok: false,
      reason: err && err.reason ? err.reason : 'json_syntax',
      detail: err instanceof Error ? err.message : String(err),
    };
  }
}

function isPlainObject(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function isValidSlug(v) {
  return typeof v === 'string' && SLUG_RE.test(v);
}

function isValidSafeUint(value, rawToken) {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0) return false;
  if (typeof rawToken !== 'string' || !UINT_TOKEN_RE.test(rawToken)) return false;
  return BigInt(rawToken) <= MAX_SAFE_UINT;
}

function hasExactKeys(obj, expectedKeys, expectedSet) {
  const keys = Object.keys(obj);
  if (keys.length !== expectedKeys.length) return false;
  for (let i = 0; i < keys.length; i += 1) {
    if (!expectedSet.has(keys[i])) return false;
  }
  return true;
}

function emptyReport() {
  return {
    status: 'reject',
    verdict: 'reject',
    transport_valid: false,
    first_offending_seq: null,
    reason: null,
    events_count: 0,
    verified_effects: 0,
    wrong_effects: 0,
    unresolved_dispatches: 0,
    blocked_events: 0,
    revoked_approvals: 0,
    run: null,
    source: null,
  };
}

function sameTuple(a, b) {
  return (
    a.task === b.task &&
    a.agent === b.agent &&
    a.seat === b.seat &&
    a.epoch === b.epoch &&
    a.scene === b.scene &&
    a.target === b.target &&
    a.branch === b.branch
  );
}

export function validateTraceBytes(bytes) {
  const report = emptyReport();
  const decoded = decodeStrictUtf8(bytes);
  if (!decoded.ok) {
    report.first_offending_seq = 0;
    report.reason = decoded.reason;
    return report;
  }

  const lines = decoded.text.split('\n');
  if (lines.length > 0 && lines[lines.length - 1] === '') {
    lines.pop();
  }
  if (lines.length === 0) {
    report.reason = 'empty_trace';
    return report;
  }

  const events = [];
  const latestObserve = new Map();
  const seatEpoch = new Map();
  const grants = new Map();
  const dispatches = new Map();
  const verifiedDispatches = new Set();

  let prevTUs = null;
  let streamRun = null;
  let streamSource = null;

  for (let i = 0; i < lines.length; i += 1) {
    let line = lines[i];
    if (line.endsWith('\r')) {
      line = line.slice(0, -1);
    }
    if (line.trim().length === 0) {
      report.first_offending_seq = i;
      report.reason = 'blank_line';
      return report;
    }

    const parsed = scanDuplicateJsonKeys(line);
    if (!parsed.ok) {
      report.first_offending_seq = i;
      report.reason = parsed.reason;
      return report;
    }

    const ev = parsed.value;
    const nums = parsed.numberTokens;
    if (!isPlainObject(ev)) {
      report.first_offending_seq = i;
      report.reason = 'event_not_object';
      return report;
    }
    if (!hasExactKeys(ev, TRACE_KEYS, TRACE_KEY_SET)) {
      report.first_offending_seq = i;
      report.reason = 'invalid_keys';
      return report;
    }
    if (ev.v !== 1 || nums.get('v') !== '1') {
      report.first_offending_seq = i;
      report.reason = 'invalid_version';
      return report;
    }
    if (!isValidSlug(ev.run) || !isValidSlug(ev.agent) || !isValidSlug(ev.task) || !isValidSlug(ev.target) || !isValidSlug(ev.branch)) {
      report.first_offending_seq = i;
      report.reason = 'invalid_slug';
      return report;
    }
    if (!VALID_SOURCES.has(ev.source)) {
      report.first_offending_seq = i;
      report.reason = 'invalid_source';
      return report;
    }
    if (!VALID_KINDS.has(ev.kind)) {
      report.first_offending_seq = i;
      report.reason = 'invalid_kind';
      return report;
    }
    if (
      !isValidSafeUint(ev.seq, nums.get('seq')) ||
      !isValidSafeUint(ev.t_us, nums.get('t_us')) ||
      !isValidSafeUint(ev.seat, nums.get('seat')) ||
      !isValidSafeUint(ev.epoch, nums.get('epoch')) ||
      !isValidSafeUint(ev.scene, nums.get('scene'))
    ) {
      report.first_offending_seq = i;
      report.reason = 'invalid_uint';
      return report;
    }
    if (ev.approval !== null && !isValidSafeUint(ev.approval, nums.get('approval'))) {
      report.first_offending_seq = i;
      report.reason = 'invalid_approval';
      return report;
    }
    if (ev.ref !== null && !isValidSafeUint(ev.ref, nums.get('ref'))) {
      report.first_offending_seq = i;
      report.reason = 'invalid_ref';
      return report;
    }
    if (ev.reason !== null && !isValidSlug(ev.reason)) {
      report.first_offending_seq = i;
      report.reason = 'invalid_reason';
      return report;
    }

    if (ev.seq !== i) {
      report.first_offending_seq = ev.seq;
      report.reason = 'seq_discontinuity';
      return report;
    }
    if (prevTUs !== null && ev.t_us < prevTUs) {
      report.first_offending_seq = i;
      report.reason = 'time_regression';
      return report;
    }
    if (streamRun === null) {
      streamRun = ev.run;
      streamSource = ev.source;
      report.run = streamRun;
      report.source = streamSource;
    } else {
      if (ev.run !== streamRun) {
        report.first_offending_seq = i;
        report.reason = 'run_mismatch';
        return report;
      }
      if (ev.source !== streamSource) {
        report.first_offending_seq = i;
        report.reason = 'source_mismatch';
        return report;
      }
    }
    prevTUs = ev.t_us;

    const obsKey = `${ev.task}\0${ev.seat}\0${ev.epoch}`;

    if (ev.kind === 'observe') {
      if (ev.ref !== null || ev.approval !== null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'observe_linkage_invalid';
        return report;
      }
      if (!seatEpoch.has(ev.seat)) {
        seatEpoch.set(ev.seat, ev.epoch);
      } else if (ev.epoch < seatEpoch.get(ev.seat)) {
        report.first_offending_seq = i;
        report.reason = 'observe_stale_epoch';
        return report;
      } else if (ev.epoch > seatEpoch.get(ev.seat)) {
        seatEpoch.set(ev.seat, ev.epoch);
      }
      latestObserve.set(obsKey, ev.seq);
    } else if (ev.kind === 'approve') {
      if (ev.ref === null || ev.approval !== null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'approve_linkage_invalid';
        return report;
      }
      if (ev.ref >= ev.seq) {
        report.first_offending_seq = i;
        report.reason = 'approve_ref_out_of_range';
        return report;
      }
      const refEv = events[ev.ref];
      if (!refEv || refEv.kind !== 'observe') {
        report.first_offending_seq = i;
        report.reason = 'approve_ref_not_observe';
        return report;
      }
      if (!sameTuple(ev, refEv)) {
        report.first_offending_seq = i;
        report.reason = 'approve_tuple_mismatch';
        return report;
      }
      if (latestObserve.get(obsKey) !== ev.ref) {
        report.first_offending_seq = i;
        report.reason = 'approve_stale_observe';
        return report;
      }
      if (!seatEpoch.has(ev.seat) || seatEpoch.get(ev.seat) !== ev.epoch) {
        report.first_offending_seq = i;
        report.reason = 'approve_stale_epoch';
        return report;
      }
      grants.set(ev.seq, {
        event: ev,
        seat: ev.seat,
        epoch: ev.epoch,
        used: false,
        revoked: false,
      });
    } else if (ev.kind === 'dispatch') {
      if (ev.ref === null || ev.approval === null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_linkage_invalid';
        return report;
      }
      if (ev.ref >= ev.seq || ev.approval >= ev.seq) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_ref_out_of_range';
        return report;
      }
      const refEv = events[ev.ref];
      if (!refEv || refEv.kind !== 'observe') {
        report.first_offending_seq = i;
        report.reason = 'dispatch_ref_not_observe';
        return report;
      }
      const grant = grants.get(ev.approval);
      if (!grant || grant.event.kind !== 'approve') {
        report.first_offending_seq = i;
        report.reason = 'dispatch_approval_not_found';
        return report;
      }
      if (grant.event.ref !== ev.ref) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_approval_ref_mismatch';
        return report;
      }
      if (grant.used) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_approval_reused';
        return report;
      }
      if (grant.revoked) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_approval_revoked';
        return report;
      }
      if (!sameTuple(ev, refEv) || !sameTuple(ev, grant.event)) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_tuple_mismatch';
        return report;
      }
      if (!seatEpoch.has(ev.seat) || seatEpoch.get(ev.seat) !== ev.epoch) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_stale_epoch';
        return report;
      }
      if (latestObserve.get(obsKey) !== ev.ref) {
        report.first_offending_seq = i;
        report.reason = 'dispatch_stale_observe';
        return report;
      }
      grant.used = true;
      dispatches.set(ev.seq, ev);
    } else if (ev.kind === 'verify') {
      if (ev.ref === null || ev.approval !== null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'verify_linkage_invalid';
        return report;
      }
      if (ev.ref >= ev.seq) {
        report.first_offending_seq = i;
        report.reason = 'verify_ref_out_of_range';
        return report;
      }
      const dispEv = dispatches.get(ev.ref);
      if (!dispEv || dispEv.kind !== 'dispatch') {
        report.first_offending_seq = i;
        report.reason = 'verify_ref_not_dispatch';
        return report;
      }
      if (verifiedDispatches.has(ev.ref)) {
        report.first_offending_seq = i;
        report.reason = 'verify_duplicate_dispatch';
        return report;
      }
      verifiedDispatches.add(ev.ref);
      if (ev.target !== dispEv.target) {
        report.wrong_effects += 1;
        if (report.first_offending_seq === null) {
          report.first_offending_seq = i;
          report.reason = 'verify_target_mismatch';
        }
      } else {
        report.verified_effects += 1;
      }
    } else if (ev.kind === 'block') {
      if (ev.ref === null || ev.approval !== null || ev.reason === null) {
        report.first_offending_seq = i;
        report.reason = 'block_linkage_invalid';
        return report;
      }
      if (ev.ref >= ev.seq) {
        report.first_offending_seq = i;
        report.reason = 'block_ref_out_of_range';
        return report;
      }
      const refEv = events[ev.ref];
      if (!refEv || refEv.kind !== 'observe') {
        report.first_offending_seq = i;
        report.reason = 'block_ref_not_observe';
        return report;
      }
      report.blocked_events += 1;
    } else if (ev.kind === 'yield') {
      if (ev.ref !== null || ev.approval !== null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'yield_linkage_invalid';
        return report;
      }
      if (seatEpoch.has(ev.seat)) {
        const prevEpoch = seatEpoch.get(ev.seat);
        if (ev.epoch <= prevEpoch) {
          report.first_offending_seq = i;
          report.reason = 'yield_epoch_not_advancing';
          return report;
        }
      }
      seatEpoch.set(ev.seat, ev.epoch);
      for (const grant of grants.values()) {
        if (grant.seat === ev.seat && !grant.used && !grant.revoked && grant.epoch < ev.epoch) {
          grant.revoked = true;
          report.revoked_approvals += 1;
        }
      }
    } else if (ev.kind === 'transfer') {
      if (ev.ref === null || ev.approval !== null || ev.reason !== null) {
        report.first_offending_seq = i;
        report.reason = 'transfer_linkage_invalid';
        return report;
      }
      if (ev.ref >= ev.seq) {
        report.first_offending_seq = i;
        report.reason = 'transfer_ref_out_of_range';
        return report;
      }
      const refEv = events[ev.ref];
      if (!refEv || refEv.kind !== 'observe') {
        report.first_offending_seq = i;
        report.reason = 'transfer_ref_not_observe';
        return report;
      }
    }

    events.push(ev);
  }

  report.events_count = events.length;
  report.unresolved_dispatches = dispatches.size - verifiedDispatches.size;
  report.transport_valid = true;

  if (report.wrong_effects > 0) {
    report.status = 'gate_fail';
    report.verdict = 'gate_fail';
  } else if (report.unresolved_dispatches > 0) {
    report.status = 'gate_fail';
    report.verdict = 'gate_fail';
    report.reason = 'unresolved_dispatch';
    report.first_offending_seq = null;
  } else {
    report.status = 'pass';
    report.verdict = 'pass';
  }
  return report;
}

export function validatePredictBytes(bytes, traceContext = null) {
  const report = emptyReport();
  const decoded = decodeStrictUtf8(bytes);
  if (!decoded.ok) {
    report.first_offending_seq = 0;
    report.reason = decoded.reason;
    return report;
  }

  const parsed = scanDuplicateJsonKeys(decoded.text);
  if (!parsed.ok) {
    report.reason = parsed.reason;
    return report;
  }

  const obj = parsed.value;
  const nums = parsed.numberTokens;
  if (!isPlainObject(obj)) {
    report.reason = 'predict_not_object';
    return report;
  }
  if (!hasExactKeys(obj, PREDICT_KEYS, PREDICT_KEY_SET)) {
    report.reason = 'invalid_keys';
    return report;
  }
  if (obj.v !== 1 || nums.get('v') !== '1') {
    report.reason = 'invalid_version';
    return report;
  }
  if (!isValidSlug(obj.run)) {
    report.reason = 'invalid_slug';
    return report;
  }
  if (!isValidSafeUint(obj.observe, nums.get('observe'))) {
    report.reason = 'invalid_observe';
    return report;
  }
  if (!Array.isArray(obj.choices) || obj.choices.length < 1 || obj.choices.length > 8) {
    report.reason = 'invalid_choices';
    return report;
  }

  const seenBranches = new Set();
  for (let i = 0; i < obj.choices.length; i += 1) {
    const c = obj.choices[i];
    if (!isPlainObject(c) || !hasExactKeys(c, CHOICE_KEYS, CHOICE_KEY_SET)) {
      report.reason = 'invalid_choice_object';
      return report;
    }
    if (!isValidSlug(c.branch) || !isValidSlug(c.target) || !isValidSlug(c.expect)) {
      report.reason = 'invalid_choice_slug';
      return report;
    }
    if (seenBranches.has(c.branch)) {
      report.reason = 'duplicate_choice_branch';
      return report;
    }
    seenBranches.add(c.branch);
  }

  report.run = obj.run;
  report.transport_valid = true;

  if (traceContext !== null) {
    if (obj.run !== traceContext.run) {
      report.status = 'reject';
      report.verdict = 'reject';
      report.transport_valid = false;
      report.reason = 'predict_run_mismatch';
      return report;
    }
    const obsEv = traceContext.events[obj.observe];
    if (!obsEv || obsEv.kind !== 'observe') {
      report.status = 'reject';
      report.verdict = 'reject';
      report.transport_valid = false;
      report.reason = 'predict_observe_not_found';
      return report;
    }
  }

  report.status = 'pass';
  report.verdict = 'pass';
  return report;
}

export function validatePairBytes(traceBytes, predictBytes) {
  const traceReport = validateTraceBytes(traceBytes);
  if (!traceReport.transport_valid) {
    return traceReport;
  }
  const decoded = decodeStrictUtf8(traceBytes);
  const lines = decoded.text.split('\n');
  if (lines.length > 0 && lines[lines.length - 1] === '') lines.pop();
  const events = lines.map((line) => JSON.parse(line.endsWith('\r') ? line.slice(0, -1) : line));

  const predictReport = validatePredictBytes(predictBytes, {
    run: traceReport.run,
    events,
  });
  if (!predictReport.transport_valid) {
    return {
      ...traceReport,
      status: 'reject',
      verdict: 'reject',
      transport_valid: false,
      reason: predictReport.reason,
    };
  }
  return traceReport;
}

function makeEvent(overrides = {}) {
  return {
    v: 1,
    run: 'r1',
    seq: 0,
    t_us: 0,
    source: 'sim',
    agent: 'a1',
    task: 't1',
    seat: 0,
    epoch: 0,
    scene: 0,
    target: 'btn_ok',
    branch: 'b1',
    approval: null,
    kind: 'observe',
    ref: null,
    reason: null,
    ...overrides,
  };
}

function toNdjson(events) {
  return Buffer.from(events.map((e) => JSON.stringify(e)).join('\n') + '\n', 'utf8');
}

function runSelfTest() {
  const failures = [];
  let passed = 0;

  function check(name, actual, expectedStatus, expectedReason = null) {
    const ok =
      actual.status === expectedStatus &&
      (expectedReason === null || actual.reason === expectedReason);
    if (ok) {
      passed += 1;
    } else {
      failures.push(
        `FAIL ${name}: got status=${actual.status} reason=${actual.reason}, expected status=${expectedStatus}${expectedReason ? ` reason=${expectedReason}` : ''}`,
      );
    }
  }

  // Positive full lifecycle
  const goodEvents = [
    makeEvent({ seq: 0, t_us: 0, kind: 'observe' }),
    makeEvent({ seq: 1, t_us: 10, kind: 'approve', ref: 0 }),
    makeEvent({ seq: 2, t_us: 20, kind: 'dispatch', ref: 0, approval: 1 }),
    makeEvent({ seq: 3, t_us: 30, kind: 'verify', ref: 2 }),
    makeEvent({ seq: 4, t_us: 40, kind: 'block', ref: 0, reason: 'policy_hold' }),
    makeEvent({ seq: 5, t_us: 50, kind: 'transfer', ref: 0 }),
    makeEvent({ seq: 6, t_us: 60, kind: 'yield', epoch: 1 }),
  ];
  check('positive_lifecycle', validateTraceBytes(toNdjson(goodEvents)), 'pass');

  // Gate fail: verify target mismatch
  const wrongTargetEvents = [
    makeEvent({ seq: 0, t_us: 0, kind: 'observe' }),
    makeEvent({ seq: 1, t_us: 10, kind: 'approve', ref: 0 }),
    makeEvent({ seq: 2, t_us: 20, kind: 'dispatch', ref: 0, approval: 1 }),
    makeEvent({ seq: 3, t_us: 30, kind: 'verify', ref: 2, target: 'btn_cancel' }),
  ];
  const wrongRes = validateTraceBytes(toNdjson(wrongTargetEvents));
  check('gate_fail_wrong_target', wrongRes, 'gate_fail', 'verify_target_mismatch');
  if (wrongRes.first_offending_seq !== 3 || wrongRes.wrong_effects !== 1 || !wrongRes.transport_valid) {
    failures.push('FAIL gate_fail_wrong_target metadata mismatch');
  } else {
    passed += 1;
  }

  // Negative: UTF-8 BOM
  const bomBuf = Buffer.concat([Buffer.from([0xef, 0xbb, 0xbf]), toNdjson([makeEvent()])]);
  check('reject_bom', validateTraceBytes(bomBuf), 'reject', 'utf8_bom');

  // Negative: empty file
  check('reject_empty', validateTraceBytes(Buffer.from('', 'utf8')), 'reject', 'empty_trace');

  // Negative: duplicate JSON key
  const dupLine = '{"v":1,"v":1,"run":"r1","seq":0,"t_us":0,"source":"sim","agent":"a1","task":"t1","seat":0,"epoch":0,"scene":0,"target":"btn","branch":"b1","approval":null,"kind":"observe","ref":null,"reason":null}\n';
  check('reject_dup_key', validateTraceBytes(Buffer.from(dupLine, 'utf8')), 'reject', 'duplicate_json_key');

  // Negative: unsafe integer literal
  const bigLine = '{"v":1,"run":"r1","seq":0,"t_us":9007199254740992,"source":"sim","agent":"a1","task":"t1","seat":0,"epoch":0,"scene":0,"target":"btn","branch":"b1","approval":null,"kind":"observe","ref":null,"reason":null}\n';
  check('reject_unsafe_int', validateTraceBytes(Buffer.from(bigLine, 'utf8')), 'reject', 'invalid_uint');

  // Negative: approval reuse
  const reuseEvents = [
    makeEvent({ seq: 0, t_us: 0, kind: 'observe' }),
    makeEvent({ seq: 1, t_us: 10, kind: 'approve', ref: 0 }),
    makeEvent({ seq: 2, t_us: 20, kind: 'dispatch', ref: 0, approval: 1 }),
    makeEvent({ seq: 3, t_us: 30, kind: 'dispatch', ref: 0, approval: 1 }),
  ];
  check('reject_approval_reuse', validateTraceBytes(toNdjson(reuseEvents)), 'reject', 'dispatch_approval_reused');

  // Negative: revoked approval after yield
  const revokedEvents = [
    makeEvent({ seq: 0, t_us: 0, kind: 'observe', epoch: 0 }),
    makeEvent({ seq: 1, t_us: 10, kind: 'approve', ref: 0, epoch: 0 }),
    makeEvent({ seq: 2, t_us: 20, kind: 'yield', epoch: 1 }),
    makeEvent({ seq: 3, t_us: 30, kind: 'observe', epoch: 1 }),
    makeEvent({ seq: 4, t_us: 40, kind: 'dispatch', ref: 0, approval: 1, epoch: 0 }),
  ];
  check('reject_revoked_approval', validateTraceBytes(toNdjson(revokedEvents)), 'reject', 'dispatch_approval_revoked');

  // Negative: blank interior line
  const blankLine = `${JSON.stringify(makeEvent({ seq: 0 }))}\n\n${JSON.stringify(makeEvent({ seq: 1, t_us: 1 }))}\n`;
  check('reject_blank_line', validateTraceBytes(Buffer.from(blankLine, 'utf8')), 'reject', 'blank_line');

  // Predict positive & negative
  const goodPredict = Buffer.from(
    JSON.stringify({
      v: 1,
      run: 'r1',
      observe: 0,
      choices: [{ branch: 'b1', target: 'btn_ok', expect: 'ok' }],
    }),
    'utf8',
  );
  check('positive_pair', validatePairBytes(toNdjson(goodEvents), goodPredict), 'pass');

  const dupBranchPredict = Buffer.from(
    JSON.stringify({
      v: 1,
      run: 'r1',
      observe: 0,
      choices: [
        { branch: 'b1', target: 'btn_ok', expect: 'ok' },
        { branch: 'b1', target: 'btn_cancel', expect: 'no' },
      ],
    }),
    'utf8',
  );
  check('reject_dup_choice_branch', validatePredictBytes(dupBranchPredict), 'reject', 'duplicate_choice_branch');

  // Initial-epoch parity self-tests (check.mjs <-> Fractalpus-Ghost-Hands-Lab.html)
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const labHtmlPath = path.join(scriptDir, 'Fractalpus-Ghost-Hands-Lab.html');
  const labHtml = fs.readFileSync(labHtmlPath, 'utf8');
  const engineMatch = labHtml.match(/<script\b[^>]*\bid=["']ghost_hands-replay-engine["'][^>]*>([\s\S]*?)<\/script>/i);
  if (!engineMatch) {
    failures.push('FAIL parity_lab_engine_extract: missing <script id="ghost_hands-replay-engine">');
  } else {
    const sandbox = {
      TextDecoder,
      Uint8Array,
      JSON,
      RegExp,
      Set,
      Map,
      Math,
      Number,
      Array,
      Object,
      String,
      Boolean,
      Error,
    };
    sandbox.globalThis = sandbox;
    const ctx = vm.createContext(sandbox);
    vm.runInContext(engineMatch[1], ctx, { filename: 'ghost_hands-replay-engine.js', timeout: 5000 });
    const labEngine = sandbox.CulReplayEngine;

    const epochTrace = (ep) =>
      Buffer.from(
        [
          { v: 1, run: 'run-ep', seq: 0, t_us: 0, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: ep, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'observe', ref: null, reason: null },
          { v: 1, run: 'run-ep', seq: 1, t_us: 1, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: ep, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'approve', ref: 0, reason: null },
          { v: 1, run: 'run-ep', seq: 2, t_us: 2, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: ep, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: 1, kind: 'dispatch', ref: 0, reason: null },
          { v: 1, run: 'run-ep', seq: 3, t_us: 3, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: ep, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'verify', ref: 2, reason: null },
        ]
          .map((e) => JSON.stringify(e))
          .join('\n') + '\n',
        'utf8',
      );
    const staleObserveTrace = Buffer.from(
      [
        { v: 1, run: 'run-ep-stale', seq: 0, t_us: 0, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 1, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'observe', ref: null, reason: null },
        { v: 1, run: 'run-ep-stale', seq: 1, t_us: 1, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 0, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'observe', ref: null, reason: null },
      ]
        .map((e) => JSON.stringify(e))
        .join('\n') + '\n',
      'utf8',
    );

    const ep0Bytes = epochTrace(0);
    const ep1Bytes = epochTrace(1);
    check('parity_epoch_1_check_mjs_pass', validateTraceBytes(ep1Bytes), 'pass', null);
    check('parity_epoch_0_check_mjs_pass', validateTraceBytes(ep0Bytes), 'pass', null);
    check('parity_stale_observe_after_epoch_1_check_mjs_reject', validateTraceBytes(staleObserveTrace), 'reject', 'observe_stale_epoch');

    const labEp1 = labEngine.validateTraceBytes(ep1Bytes);
    if (labEp1 && labEp1.ok === true && labEp1.parseValid !== false && labEp1.gatePass !== false) {
      passed += 1;
    } else {
      failures.push(`FAIL parity_epoch_1_lab_pass: ${JSON.stringify(labEp1)}`);
    }
    const labEp0 = labEngine.validateTraceBytes(ep0Bytes);
    if (labEp0 && labEp0.ok === true && labEp0.parseValid !== false && labEp0.gatePass !== false) {
      passed += 1;
    } else {
      failures.push(`FAIL parity_epoch_0_lab_pass: ${JSON.stringify(labEp0)}`);
    }
    const labStale = labEngine.validateTraceBytes(staleObserveTrace);
    if (labStale && labStale.ok === false && labStale.firstErrorSeq === 1) {
      passed += 1;
    } else {
      failures.push(`FAIL parity_stale_observe_after_epoch_1_lab_reject: ${JSON.stringify(labStale)}`);
    }

    const staleDispatchEpochTrace = Buffer.from(
      [
        { v: 1, run: 'run-ep-stale-dispatch', seq: 0, t_us: 0, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 0, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'observe', ref: null, reason: null },
        { v: 1, run: 'run-ep-stale-dispatch', seq: 1, t_us: 1, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 0, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'approve', ref: 0, reason: null },
        { v: 1, run: 'run-ep-stale-dispatch', seq: 2, t_us: 2, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 1, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'observe', ref: null, reason: null },
        { v: 1, run: 'run-ep-stale-dispatch', seq: 3, t_us: 3, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 0, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: 1, kind: 'dispatch', ref: 0, reason: null },
        { v: 1, run: 'run-ep-stale-dispatch', seq: 4, t_us: 4, source: 'sim', agent: 'agent-a', task: 'task-1', seat: 0, epoch: 0, scene: 1, target: 'btn-ok', branch: 'branch-a', approval: null, kind: 'verify', ref: 3, reason: null },
      ]
        .map((e) => JSON.stringify(e))
        .join('\n') + '\n',
      'utf8',
    );
    const staleDispatchRes = validateTraceBytes(staleDispatchEpochTrace);
    check('parity_stale_dispatch_epoch_check_mjs_reject', staleDispatchRes, 'reject', 'dispatch_stale_epoch');
    if (staleDispatchRes.first_offending_seq === 3) {
      passed += 1;
    } else {
      failures.push(`FAIL parity_stale_dispatch_epoch_check_mjs_seq: got ${staleDispatchRes.first_offending_seq}, expected 3`);
    }
    const labStaleDispatch = labEngine.validateTraceBytes(staleDispatchEpochTrace);
    if (labStaleDispatch && labStaleDispatch.ok === false && labStaleDispatch.firstErrorSeq === 3) {
      passed += 1;
    } else {
      failures.push(`FAIL parity_stale_dispatch_epoch_lab_reject: ${JSON.stringify(labStaleDispatch)}`);
    }
  }

  // Optional manifest fixtures
  const manifestPath = path.join(scriptDir, 'fixtures', 'manifest.json');
  if (fs.existsSync(manifestPath)) {
    const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf8'));
    const entries = Array.isArray(manifest) ? manifest : manifest.fixtures || [];
    for (const entry of entries) {
      const relFile = entry.file || entry.trace || entry.path;
      const entryPath = path.join(scriptDir, 'fixtures', relFile);
      const entryBytes = fs.readFileSync(entryPath);
      const entryKind = entry.kind || (entry.predict ? 'predict' : 'trace');
      if (entryKind === 'provenance') continue;
      let res;
      if (entryKind === 'predict') {
        if (entry.pair_with) {
          const pairBytes = fs.readFileSync(path.join(scriptDir, 'fixtures', entry.pair_with));
          res = validatePairBytes(pairBytes, entryBytes);
        } else {
          res = validatePredictBytes(entryBytes);
        }
      } else if (entry.predict) {
        const predictBytes = fs.readFileSync(path.join(scriptDir, 'fixtures', entry.predict));
        res = validatePairBytes(entryBytes, predictBytes);
      } else {
        res = validateTraceBytes(entryBytes);
      }
      const expectStatus = entry.expected_status || entry.expect_status || entry.expect || 'pass';
      const label = `fixture:${entry.name || relFile}`;
      check(label, res, expectStatus, entry.expect_reason || null);
      if (Object.prototype.hasOwnProperty.call(entry, 'expected_first_offending_seq')) {
        if (res.first_offending_seq === entry.expected_first_offending_seq) {
          passed += 1;
        } else {
          failures.push(
            `FAIL ${label} first_offending_seq: got ${res.first_offending_seq}, expected ${entry.expected_first_offending_seq}`,
          );
        }
      }
    }
  }

  console.log(`self-test: ${passed} passed, ${failures.length} failed`);
  for (const f of failures) {
    console.error(f);
  }
  return failures.length === 0 ? 0 : 1;
}

function main() {
  const args = process.argv.slice(2);
  if (args.includes('--self-test')) {
    process.exit(runSelfTest());
  }

  let tracePath = null;
  let predictPath = null;
  let jsonOut = false;

  for (let i = 0; i < args.length; i += 1) {
    if (args[i] === '--trace' && i + 1 < args.length) {
      tracePath = args[i + 1];
      i += 1;
    } else if (args[i] === '--predict' && i + 1 < args.length) {
      predictPath = args[i + 1];
      i += 1;
    } else if (args[i] === '--json') {
      jsonOut = true;
    }
  }

  if (tracePath === null) {
    console.error('Usage: node docs/ghost-hands/check.mjs --trace <path.ndjson> [--predict <path.json>] [--json] | --self-test');
    process.exit(2);
  }

  const traceBytes = fs.readFileSync(tracePath);
  const result =
    predictPath !== null
      ? validatePairBytes(traceBytes, fs.readFileSync(predictPath))
      : validateTraceBytes(traceBytes);

  if (jsonOut) {
    console.log(JSON.stringify(result, null, 2));
  } else {
    console.log(
      `${result.status} verdict=${result.verdict} transport_valid=${result.transport_valid} events=${result.events_count} verified=${result.verified_effects} wrong=${result.wrong_effects} unresolved=${result.unresolved_dispatches} blocked=${result.blocked_events} revoked=${result.revoked_approvals}` +
        (result.reason ? ` reason=${result.reason}` : '') +
        (result.first_offending_seq !== null ? ` first_offending_seq=${result.first_offending_seq}` : ''),
    );
  }

  process.exit(result.status === 'pass' ? 0 : 1);
}

const isDirectRun =
  process.argv[1] && path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));
if (isDirectRun) {
  main();
}
