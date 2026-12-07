// SolarProof live check for GenLayer studionet: fee-aware, one transaction
// at a time, resumable, and every verdict read back from the contract.
//
//   CONTRACT=0x<deployed instance> node deploy/live-check.mjs
//
// Environment (no key is needed: the account here is a throwaway account
// created by this script and funded by the Studio faucet, sim_fundAccount):
//   CONTRACT            deployed SolarProof instance (required)
//   EXPECTED_DEPLOYER   optional: get_owner() must equal it
//   STATE_FILE          default live-check.state.local.json (git-ignored, mode 600)
//   RESULTS_FILE        default live-check-results.json
//   RPC_MIN_INTERVAL_MS / RPC_MAX_PER_MINUTE   pacing, default 2500 ms / 24 (Studio allows about 30 a minute)
//   POLL_MS / WAIT_MINUTES                     finalization polling, default 10000 ms / 20 min per transaction
//
// The three cases are chosen from real Open-Meteo archive values for
// Berlin (52.52, 13.405), capacity 5,000 W, verified by plain curl on
// 2026-12-08:
//   (a) PLAUSIBLE     2026-06-15, claimed 30,000 Wh — sunshine 42,534 s,
//                     expected 44,306.25 Wh, max 59,075.0 Wh
//   (b) IMPLAUSIBLE   2026-01-15, claimed 50,000 Wh — sunshine 15,344 s,
//                     expected 15,983.33 Wh, max 21,311.11 Wh
//   (c) UNVERIFIABLE  2027-06-15, claimed 30,000 Wh — the archive has no
//                     future data (range ends 2026-12-07), so the fetch
//                     answers 400 and there is no record to judge.
//
// Resuming: each transaction's hash is written to STATE_FILE as soon as it
// is sent. Running the same command again confirms a transaction that was
// sent earlier instead of sending it again, and continues with the next
// step. The state file also holds the throwaway account's key; it is
// removed from it when the run finishes.
//
// Exit codes: 0 all checks pass · 1 a check failed · 2 bad configuration ·
// 3 the RPC answered with a rate limit (stopped, nothing retried) ·
// 4 a transaction is still pending (run again later) · 5 a send has an
// unknown outcome (read the message; nothing was re-sent).
import { writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  ConfigError, fileStore, isAddress, openJournal, sameAddress,
  sendOnce, succeeded,
} from "./v2-helpers.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const STOP_ERRORS = new Set(["RateLimitError", "PendingError", "UnknownOutcomeError", "ConfigError"]);

// The three live cases: Berlin, 5,000 W, real Open-Meteo archive values.
export const INSTALLATION = "berlin-rooftop-1";
export const LAT = "52.52";
export const LON = "13.405";
export const CAPACITY = 5000;
export const CASE_PLAUSIBLE = { date: "2026-06-15", claimed: 30000, expected: 44306.25, max: 59075.0, sunshine: 42534 };
export const CASE_IMPLAUSIBLE = { date: "2026-01-15", claimed: 50000, expected: 15983.33, max: 21311.11, sunshine: 15344 };
export const CASE_UNVERIFIABLE = { date: "2027-06-15", claimed: 30000 };
export const FUNDING_GEN = 3;

const num = (v) => Number(v);
const finalizedWithMajority = (info) =>
  Boolean(info) && info.status === "FINALIZED" && info.consensus === "MAJORITY_AGREE" && succeeded(info);

export async function runLiveCheck({ chain, journal, expectedDeployer = "", log = console.log, onProgress = () => {} }) {
  const results = {
    network: "studionet", chainId: 61999, version: "solarproof-1",
    contract: chain.contract,
    explorer: chain.explorer ? `${chain.explorer}/address/${chain.contract}` : null,
    installation: INSTALLATION, latitude: LAT, longitude: LON, capacityW: CAPACITY,
    cases: { plausible: CASE_PLAUSIBLE, implausible: CASE_IMPLAUSIBLE, unverifiable: CASE_UNVERIFIABLE },
    startedAt: journal.data.startedAt, resumed: journal.resumed,
    accounts: {}, transactions: {}, checks: [],
  };

  const accounts = await journal.memo("accounts", async () => ({ caller: chain.newAccount() }));
  const caller = accounts.caller;
  results.accounts.caller = caller.address;
  await journal.memo("funded:caller", async () => {
    await chain.fund(caller.address, FUNDING_GEN);
    log(`funded caller ${caller.address} with ${FUNDING_GEN} GEN`);
    return FUNDING_GEN;
  });

  async function tx(label, fn, args, value = 0n, expectRefusal = false) {
    const info = await sendOnce(journal, chain, label,
      { key: caller.key, from: caller.address, fn, args, value, expectRefusal }, log);
    const record = { ...info, contract: chain.contract };
    results.transactions[label] = record;
    onProgress(results);
    if (!expectRefusal && !finalizedWithMajority(info)) {
      throw new Error(`${fn} ${info.tx} ended ${info.status} / ${info.consensus} / ${info.execution}`);
    }
    return record;
  }

  async function check(name, expect, fn) {
    const entry = { name, expect, contract: chain.contract };
    try {
      const out = await fn(entry);
      Object.assign(entry, out || {});
      entry.pass = Boolean(entry.pass);
    } catch (e) {
      if (e && STOP_ERRORS.has(e.name)) throw e;
      entry.pass = false;
      entry.error = String(e && e.message ? e.message : e).replace(/\s+/g, " ").slice(0, 400);
    }
    results.checks.push(entry);
    log(`${entry.pass ? "PASS" : "FAIL"}  ${entry.name}${entry.error ? " — " + entry.error : ""}`);
    onProgress(results);
    return entry;
  }

  const count = () => chain.read("get_verification_count", []);
  const recordOf = (id) => chain.readJson("get_verification", [id]);
  const claimOf = (id) => chain.readJson("get_claim", [id]);

  async function submitAndVerify(tag, { date, claimed }) {
    const claimTx = await tx(`submit claim ${tag}`, "submit_claim",
      [INSTALLATION, date, claimed, CAPACITY, LAT, LON, ""]);
    const claimId = num(await journal.memo(`claimId:${tag}`, () => chain.read("get_claim_count", [])));
    const claim = await journal.memo(`claim:${tag}`, () => claimOf(claimId));
    const before = num(await journal.memo(`count:before-${tag}`, () => count()));
    await tx(`verify ${tag}`, "verify", [claimId]);
    const after = num(await journal.memo(`count:after-${tag}`, () => count()));
    const verificationId = after;
    const record = await journal.memo(`record:${tag}`, () => recordOf(verificationId));
    const recomputed = await journal.memo(`recomputed:${tag}`, () => chain.read("recompute_verdict", [verificationId]));
    return { claimTx, claimId, claim, before, after, verificationId, record, recomputed };
  }

  await check("submit the plausible claim and read it back",
    "get_claim() returns the June claim as submitted", async () => {
      const out = await submitAndVerify("plausible", CASE_PLAUSIBLE);
      return { ...out,
        pass: out.claim.installation_id === INSTALLATION && out.claim.date === CASE_PLAUSIBLE.date
          && num(out.claim.claimed_wh) === CASE_PLAUSIBLE.claimed
          && num(out.claim.capacity_w) === CAPACITY
          && out.record.verdict === "PLAUSIBLE" && out.record.status === 200
          && out.record.sunshine_seconds === CASE_PLAUSIBLE.sunshine
          && out.record.expected_wh === CASE_PLAUSIBLE.expected
          && out.record.max_wh === CASE_PLAUSIBLE.max
          && out.record.data_ok === true && out.recomputed === "PLAUSIBLE" };
    });

  await check("verify the implausible January claim",
    "IMPLAUSIBLE: 50,000 Wh claimed on a day whose max is 21,311.11 Wh; recompute_verdict() agrees", async () => {
      const out = await submitAndVerify("implausible", CASE_IMPLAUSIBLE);
      return { ...out,
        pass: out.record.verdict === "IMPLAUSIBLE" && out.record.status === 200
          && out.record.sunshine_seconds === CASE_IMPLAUSIBLE.sunshine
          && out.record.expected_wh === CASE_IMPLAUSIBLE.expected
          && out.record.max_wh === CASE_IMPLAUSIBLE.max
          && out.record.data_ok === true && out.recomputed === "IMPLAUSIBLE" };
    });

  await check("verify the future-date claim",
    "UNVERIFIABLE: the archive has no data for 2027-06-15 (400); recompute_verdict() agrees", async () => {
      const out = await submitAndVerify("unverifiable", CASE_UNVERIFIABLE);
      return { ...out,
        pass: out.record.verdict === "UNVERIFIABLE" && out.record.status === 400
          && out.record.data_ok === false && out.recomputed === "UNVERIFIABLE" };
    });

  await check("read back all three verification records",
    "list_verifications() returns UNVERIFIABLE, IMPLAUSIBLE and PLAUSIBLE, newest first", async () => {
      const list = await journal.memo("list", () => chain.readJson("list_verifications", [10]));
      const newest = list.slice(0, 3);
      const verdicts = newest.map((r) => r.verdict);
      const owner = await journal.memo("owner", () => chain.read("get_owner", []));
      const ownerOk = !expectedDeployer || sameAddress(owner, expectedDeployer);
      return { list, owner,
        pass: ownerOk && list.length >= 3 && verdicts[0] === "UNVERIFIABLE"
          && verdicts[1] === "IMPLAUSIBLE" && verdicts[2] === "PLAUSIBLE"
          && newest.every((r) => r.installation_id === INSTALLATION) };
    });

  results.passed = results.checks.filter((c) => c.pass).length;
  results.failed = results.checks.length - results.passed;
  results.finishedAt = new Date().toISOString();
  return results;
}

// Removes what is only needed to resume (the throwaway key).
export function scrubJournal(journal) {
  const memo = journal.data.memo;
  if (memo.accounts && memo.accounts.caller) delete memo.accounts.caller.key;
  journal.data.finishedAt = new Date().toISOString();
  journal.save();
}

// --------------------------------------------------------------------- CLI
async function main() {
  const env = process.env;
  const contractAddress = (env.CONTRACT || "").trim();
  const expectedDeployer = (env.EXPECTED_DEPLOYER || "").trim();
  if (!isAddress(contractAddress)) throw new ConfigError("CONTRACT env must be the 0x address of the deployed SolarProof instance");
  if (expectedDeployer && !isAddress(expectedDeployer)) throw new ConfigError("EXPECTED_DEPLOYER must be a 0x address");
  const stateFile = path.resolve(ROOT, env.STATE_FILE || "live-check.state.local.json");
  if (!/\.local\.json$/.test(stateFile)) throw new ConfigError("STATE_FILE must end in .local.json (git-ignored): it holds a throwaway key while a run is open");
  const resultsFile = path.resolve(ROOT, env.RESULTS_FILE || "live-check-results.json");

  const journal = openJournal(fileStore(stateFile), { contract: contractAddress.toLowerCase() });
  if (journal.data.finishedAt) {
    console.log(`This run already finished at ${journal.data.finishedAt} (${path.basename(stateFile)}). Move that file away to start a new run.`);
    return 0;
  }
  const { createStudioChain } = await import("./studio-chain.mjs");
  const chain = createStudioChain({ contract: contractAddress });
  const guard = chain.guard;
  const writeResults = (r) => writeFileSync(resultsFile, JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2) + "\n");
  let latest = null;
  console.log(`SolarProof live check · ${contractAddress}${journal.resumed ? " · RESUMING from " + path.basename(stateFile) : ""}`);
  try {
    const results = await runLiveCheck({ chain, journal, expectedDeployer, onProgress: (r) => { latest = r; } });
    results.rpcRequests = guard.total;
    writeResults(results);
    // The throwaway key is removed once every check passed. After a failed
    // run the state stays as it is, so the same command can be run again
    // (finished transactions are never re-sent); delete the state file by
    // hand when the failure has been looked at.
    if (results.failed === 0) scrubJournal(journal);
    else console.log(`State kept in ${path.basename(stateFile)} (mode 600, git-ignored; holds a throwaway key only).`);
    console.log(`\n${results.passed} of ${results.checks.length} checks pass · ${Object.keys(results.transactions).length} transactions · ${guard.total} RPC requests in this process`);
    console.log(`Wrote ${path.basename(resultsFile)}`);
    return results.failed === 0 ? 0 : 1;
  } catch (e) {
    if (latest) writeResults({ ...latest, finishedAt: null, stopped: { reason: e.name, message: e.message, at: new Date().toISOString() }, rpcRequests: guard.total });
    throw e;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then((code) => process.exit(code), (e) => {
    const stop = e && STOP_ERRORS.has(e.name);
    console.error(`\n${stop ? "STOPPED" : "ERROR"}: ${e && e.message ? e.message : e}`);
    if (stop && e.name !== "ConfigError") console.error("The run state is saved. Nothing is retried automatically.");
    process.exit(stop ? e.exitCode : 1);
  });
}
