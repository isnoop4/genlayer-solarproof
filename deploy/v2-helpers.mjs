// Pure helpers for the Milestone 2 deploy / live-check scripts. Nothing in
// this file talks to a chain or imports a chain library, so every function
// can be unit-tested offline (tests/v2-helpers.test.mjs).
import { existsSync, readFileSync, writeFileSync, renameSync, chmodSync } from "node:fs";

export const GEN = 10n ** 18n;
export const ZERO_ADDRESS = "0x" + "0".repeat(40);
// A payee that sends the paying transaction also pays its own fee, so its
// balance rises by a little less than the payout.
export const FEE_SLACK = 2n * 10n ** 15n; // 0.002 GEN

export const isAddress = (v) => /^0x[0-9a-fA-F]{40}$/.test(String(v || ""));
export const isKey = (v) => /^0x[0-9a-fA-F]{64}$/.test(String(v || ""));
export const sameAddress = (a, b) =>
  String(a || "").toLowerCase().replace(/^0x/, "") === String(b || "").toLowerCase().replace(/^0x/, "") && String(a || "") !== "";
export const with0x = (v) => (String(v).startsWith("0x") ? String(v) : "0x" + String(v));

// Marker for an Address argument. The chain adapter turns it into a
// CalldataAddress (a plain "0x..." string would reach the contract as str).
export const A = (hex) => ({ $address: with0x(hex) });
export const isAddressArg = (v) => Boolean(v) && typeof v === "object" && typeof v.$address === "string";

// ------------------------------------------------------------- stop reasons
export class RateLimitError extends Error {
  constructor(message) { super(message); this.name = "RateLimitError"; this.exitCode = 3; }
}
export class PendingError extends Error {
  constructor(message) { super(message); this.name = "PendingError"; this.exitCode = 4; }
}
export class UnknownOutcomeError extends Error {
  constructor(message) { super(message); this.name = "UnknownOutcomeError"; this.exitCode = 5; }
}
export class ConfigError extends Error {
  constructor(message) { super(message); this.name = "ConfigError"; this.exitCode = 2; }
}

// ------------------------------------------------------------------ fees
export function pickFees(est) {
  if (!est || est.distribution === undefined || est.feeValue === undefined) throw new Error("fee estimate has no distribution / feeValue");
  const fees = { distribution: est.distribution, feeValue: est.feeValue };
  if (est.messageAllocations) fees.messageAllocations = est.messageAllocations;
  return fees;
}

// ------------------------------------------------------------- rate guard
// Paces every RPC request (minimum gap + a sliding one-minute cap) and trips
// for good on the first rate-limit answer: after that every call throws
// immediately, so no library-internal retry can keep hitting the RPC.
export function looksRateLimited(status, bodyText) {
  if (Number(status) === 429) return true;
  return /rate.?limit|too many requests/i.test(String(bodyText || "").slice(0, 2000));
}

export function createRateGuard({ minIntervalMs = 2500, maxPerMinute = 24, now = () => Date.now(), sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  const sent = [];
  let tripped = null;
  let chain = Promise.resolve();
  const guard = {
    get tripped() { return tripped; },
    get count() { return guard.total; },
    total: 0,
    // Resolves when the next request may go out. Requests are serialised.
    before() {
      const turn = chain.then(async () => {
        if (tripped) throw new RateLimitError(tripped);
        for (;;) {
          const t = now();
          while (sent.length && t - sent[0] >= 60000) sent.shift();
          let wait = 0;
          if (sent.length) wait = Math.max(wait, sent[sent.length - 1] + minIntervalMs - t);
          if (sent.length >= maxPerMinute) wait = Math.max(wait, sent[0] + 60000 - t);
          if (wait <= 0) break;
          await sleep(wait);
        }
        if (tripped) throw new RateLimitError(tripped);
        sent.push(now());
        guard.total += 1;
      });
      chain = turn.catch(() => {});
      return turn;
    },
    // Call with every answer. Throws (and trips) on a rate-limit answer.
    inspect(status, bodyText) {
      if (looksRateLimited(status, bodyText)) {
        tripped = `The RPC answered with a rate limit (HTTP ${status}). Stopped after ${guard.total} request(s); nothing is retried. `
          + "Wait for the limit to clear, then run the same command again: it resumes from the saved state.";
        throw new RateLimitError(tripped);
      }
    },
  };
  return guard;
}

// Wraps a fetch so that requests to `rpcUrl` go through the guard.
export function guardedFetch(baseFetch, rpcUrl, guard) {
  const target = String(rpcUrl).replace(/\/+$/, "");
  return async function fetchWithGuard(input, init) {
    const url = String(typeof input === "string" ? input : input && input.url ? input.url : input).replace(/\/+$/, "");
    if (url !== target) return baseFetch(input, init);
    await guard.before();
    const response = await baseFetch(input, init);
    let text = "";
    try { text = await response.clone().text(); } catch { text = ""; }
    // Only the error part of a JSON-RPC answer can announce a rate limit;
    // a successful result that happens to contain the words must not trip.
    let errorText = "";
    if (response.status >= 400) errorText = text;
    else {
      try { const j = JSON.parse(text); if (j && j.error) errorText = JSON.stringify(j.error); } catch { errorText = ""; }
    }
    guard.inspect(response.status, response.status === 429 ? "rate limit" : errorText);
    return response;
  };
}

// ---------------------------------------------------------------- journal
// Local JSON record of a run: remembered values (accounts, secrets, balances
// read before a payout) and, per step, the transaction that was sent. A
// re-run reads it and continues; a step that already has a hash is only
// confirmed, never sent again.
const jsonReplacer = (_k, v) => (typeof v === "bigint" ? v.toString() : v);

export function memoryStore(initial) {
  let text = initial === undefined ? null : JSON.stringify(initial);
  return { load: () => (text === null ? null : JSON.parse(text)), save: (data) => { text = JSON.stringify(data, jsonReplacer); }, get text() { return text; } };
}

export function fileStore(path) {
  return {
    load: () => (existsSync(path) ? JSON.parse(readFileSync(path, "utf8")) : null),
    save: (data) => {
      const tmp = path + ".tmp";
      writeFileSync(tmp, JSON.stringify(data, jsonReplacer, 2) + "\n", { mode: 0o600 });
      renameSync(tmp, path);
      try { chmodSync(path, 0o600); } catch { /* best effort */ }
    },
  };
}

export function openJournal(store, identity = {}) {
  let data = store.load();
  if (data) {
    for (const [k, v] of Object.entries(identity)) {
      if (JSON.stringify(data.identity ? data.identity[k] : undefined) !== JSON.stringify(v)) {
        throw new ConfigError(`The saved run state belongs to a different run (${k}: saved ${JSON.stringify(data.identity && data.identity[k])}, now ${JSON.stringify(v)}). `
          + "Move the state file away to start a new run, or restore the original settings to resume.");
      }
    }
  } else {
    data = { identity, startedAt: new Date().toISOString(), memo: {}, steps: {}, order: [] };
    store.save(data);
  }
  const journal = {
    data,
    resumed: Object.keys(data.steps).length > 0 || Object.keys(data.memo).length > 0,
    save: () => store.save(data),
    has: (key) => Object.prototype.hasOwnProperty.call(data.memo, key),
    get: (key) => data.memo[key],
    set(key, value) { data.memo[key] = JSON.parse(JSON.stringify(value, jsonReplacer)); store.save(data); return data.memo[key]; },
    // Remember the result of `fn` so a resumed run does not repeat it.
    async memo(key, fn) {
      if (journal.has(key)) return data.memo[key];
      return journal.set(key, await fn());
    },
    step: (key) => data.steps[key] || null,
    setStep(key, record) {
      if (!data.steps[key]) data.order.push(key);
      data.steps[key] = record; store.save(data); return record;
    },
  };
  return journal;
}

// One transaction per step, sent at most once.
//   chain.nonce(address)        -> number of transactions the sender has sent
//   chain.send(request)         -> { hash, ...extra }   (signs and submits)
//   chain.wait(hash)            -> { tx, status, consensus, execution }
// States in the journal: "sending" (about to submit), "sent" (hash known),
// "done" (final result known).
export async function sendOnce(journal, chain, key, request, log = () => {}) {
  const saved = journal.step(key);
  if (saved && saved.state === "done") { log(`  = ${key}: already finalized (${saved.info.tx})`); return saved.info; }
  let record = saved;
  if (record && record.state === "sending") {
    const nonce = await chain.nonce(request.from);
    if (nonce !== record.nonce) {
      throw new UnknownOutcomeError(`Step "${key}" was interrupted while sending and the sender's transaction count moved from ${record.nonce} to ${nonce}: `
        + "the transaction may have been accepted but its hash was not saved. Nothing was re-sent. Look the sender up on the explorer, "
        + `then either add the hash to the state file (steps["${key}"] = {"state":"sent","hash":"0x..."}) or remove that step to send it again.`);
    }
    log(`  ~ ${key}: earlier attempt never left this machine (transaction count unchanged), sending now`);
    record = null;
  }
  if (!record) {
    const nonce = await chain.nonce(request.from);
    journal.setStep(key, { state: "sending", nonce, fn: request.fn, from: request.from, at: new Date().toISOString() });
    const sent = await chain.send(request);
    const { hash, ...extra } = sent;
    record = journal.setStep(key, { state: "sent", nonce, fn: request.fn, from: request.from, hash, extra, at: new Date().toISOString() });
    log(`  > ${key}: sent ${hash}`);
  } else {
    log(`  ~ ${key}: confirming the transaction sent earlier (${record.hash}), not sending again`);
  }
  const final = await chain.wait(record.hash);
  const info = { ...final, ...(record.extra || {}), tx: record.hash };
  journal.setStep(key, { ...record, state: "done", info });
  return info;
}

export const succeeded = (info) => Boolean(info) && info.execution === "FINISHED_WITH_RETURN";
// A refusal that is on-chain: finalized and not a success.
export const refusedOnChain = (info) => Boolean(info) && info.status === "FINALIZED" && info.execution !== "FINISHED_WITH_RETURN";

// ----------------------------------------------------------------- payout
// before / after: { payee, contract } balances in wei (bigint or string).
export function payoutProof({ payee, amount, payeeIsSender, before, after }) {
  const amt = BigInt(amount);
  const payeeChange = BigInt(after.payee) - BigInt(before.payee);
  const contractChange = BigInt(after.contract) - BigInt(before.contract);
  const contractOk = contractChange === -amt;
  const payeeOk = payeeIsSender ? payeeChange <= amt && payeeChange >= amt - FEE_SLACK : payeeChange === amt;
  return {
    payee, amount: amt.toString(), payeeIsSender: Boolean(payeeIsSender),
    before: { payee: BigInt(before.payee).toString(), contract: BigInt(before.contract).toString() },
    after: { payee: BigInt(after.payee).toString(), contract: BigInt(after.contract).toString() },
    payeeChange: payeeChange.toString(), contractChange: contractChange.toString(),
    arrived: amt > 0n && contractOk && payeeOk,
  };
}

// A payment INTO the contract: the contract balance must rise by exactly it.
export function depositProof({ amount, before, after }) {
  const change = BigInt(after) - BigInt(before);
  return { amount: BigInt(amount).toString(), before: BigInt(before).toString(), after: BigInt(after).toString(), change: change.toString(), arrived: change === BigInt(amount) };
}

export const formatGen = (wei) => {
  const v = BigInt(wei); const neg = v < 0n; const a = neg ? -v : v;
  const frac = (a % GEN).toString().padStart(18, "0").replace(/0+$/, "");
  return (neg ? "-" : "") + (a / GEN).toString() + (frac ? "." + frac : "");
};

// --------------------------------------------------------------- snapshot
// market_snapshot() + recent_activity() -> the shape the page's recorded
// fallback reads (docs/chain.js stateFromLegacy).
export function toRecordedSnapshot(market, activity, readAt) {
  if (!market || typeof market !== "object" || !market.config || !Array.isArray(market.listings)) throw new Error("market_snapshot() answer has no config / listings");
  const act = activity && typeof activity === "object" ? activity : {};
  const verdicts = {};
  const listings = market.listings.map((l) => {
    const { verdict, ...rest } = l;
    verdicts[String(l.id)] = verdict || null;
    return rest;
  });
  return {
    readAt,
    source: "market_snapshot + recent_activity",
    config: market.config,
    contract_balance: String(market.contract_balance),
    listings,
    verdicts,
    escrow: (Array.isArray(market.sellers) ? market.sellers : []).map((s) => ({ seller: s.seller, escrow: s.escrow })),
    purchases: Array.isArray(act.purchases) ? act.purchases : [],
    tickets: Array.isArray(act.tickets) ? act.tickets : [],
  };
}

// --------------------------------------------------------------- recorded
const isTx = (v) => typeof v === "string" && /^0x[0-9a-fA-F]{64}$/.test(v);
const event = (label, t, instance) => ({
  label: String(label),
  tx: isTx(t && t.tx) ? t.tx : null,
  status: String((t && t.status) || ""),
  execution: String((t && t.execution) || ""),
  refused: Boolean(t && t.refused === true),
  ...(instance ? { instance } : {}),
});

// deployment.json + live-check-results.json + the state snapshot ->
// docs/recorded.json. Only what those records contain; nothing invented.
export function buildRecorded({ deployment, live = null, snapshot = null, testDeployment = null }) {
  if (!deployment || !isAddress(deployment.contractAddress)) throw new Error("deployment.json has no contractAddress");
  if (deployment.version !== "milestone-2") throw new Error(`deployment.json is "${deployment.version}", expected milestone-2`);
  if (snapshot && (!snapshot.config || snapshot.config.version !== "milestone-2")) throw new Error("the state snapshot is not from a milestone-2 contract");
  const liveMatches = Boolean(live) && live.version === "milestone-2" && Boolean(live.finishedAt)
    && (sameAddress(live.contract, deployment.contractAddress) || (!live.contract && Boolean(testDeployment) && sameAddress(live.testContract, testDeployment.contractAddress)));
  const activity = [];
  activity.push(event("Deploy the milestone-2 contract", deployment.deployStatus || { tx: deployment.deployTx }));
  for (const [id, t] of Object.entries(deployment.seedTxs || {})) {
    const listing = (deployment.listings || []).find((l) => String(l.id) === String(id));
    activity.push(event(`create_listing #${id}${listing ? " — " + listing.title : ""}`, t));
  }
  if (testDeployment && testDeployment.deployTx && liveMatches) {
    activity.push(event("Test instance · deploy a second copy of the contract for the scripted checks", testDeployment.deployStatus || { tx: testDeployment.deployTx }, "test"));
  }
  const checks = [];
  if (liveMatches) {
    for (const [label, t] of Object.entries(live.transactions || {})) activity.push(event(label, t, t && t.instance === "test" ? "test" : undefined));
    for (const c of live.checks || []) {
      checks.push({ name: String(c.name), expect: String(c.expect || ""), pass: c.pass === true, http: null, ...(c.instance === "test" ? { instance: "test" } : {}) });
    }
  }
  const seen = new Set();
  const unique = activity.filter((e) => (e.tx ? (seen.has(e.tx) ? false : (seen.add(e.tx), true)) : true));
  const testInstance = liveMatches && isAddress(live.testContract) ? live.testContract : null;
  return {
    note: "Recorded from deployment.json, live-check-results.json and tools/snapshot.mjs by tools/build-recorded.mjs.",
    network: deployment.network,
    chainId: deployment.chainId,
    version: "milestone-2",
    contract: deployment.contractAddress,
    deployer: deployment.deployer,
    deployedAt: deployment.deployedAt,
    seedGateway: deployment.seedGateway,
    seedDisputeWindowSeconds: deployment.seedDisputeWindowSeconds,
    listings: (deployment.listings || []).map((l) => ({ ...l, price_wei: String(BigInt(l.price_wei)) })),
    testInstance,
    liveCheckCore: liveMatches ? live.coreOn || null : null,
    liveCheckStartedAt: liveMatches ? live.startedAt : null,
    liveCheckFinishedAt: liveMatches ? live.finishedAt : null,
    checks,
    activity: unique,
    ...(snapshot ? { snapshot } : {}),
  };
}
