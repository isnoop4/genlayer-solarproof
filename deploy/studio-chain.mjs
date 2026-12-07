// Studionet adapter for the Milestone 2 scripts (genlayer-js 2.x, fee-aware).
// Everything that touches the RPC goes through one guarded fetch: requests
// are paced under the Studio limit and the first rate-limit answer stops the
// run for good (deploy/v2-helpers.mjs createRateGuard).
//
// The adapter interface (also implemented by the offline test double in
// tests/helpers/direct-chain.mjs):
//   newAccount() -> { address, key }      throwaway account
//   fund(address, gen)                    Studio faucet (sim_fundAccount)
//   balance(address) -> bigint            eth_getBalance
//   nonce(address) -> number              eth_getTransactionCount
//   read(fn, args) / readJson(fn, args)   contract view
//   send({ key, from, fn, args, value, expectRefusal }) -> { hash, feeSource, ... }
//   wait(hash) -> { tx, status, consensus, execution }
import { hexToBytes } from "viem";
import { createAccount, createClient, generatePrivateKey } from "genlayer-js";
import { studionet } from "genlayer-js/chains";
import { CalldataAddress } from "genlayer-js/types";
import { PendingError, RateLimitError, createRateGuard, guardedFetch, isAddressArg, pickFees } from "./v2-helpers.mjs";

export const DEFAULT_RPC = "https://studio.genlayer.com/api";
export const EXPLORER = "https://explorer-studio.genlayer.com";
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const shortError = (e) => String(e && e.message ? e.message : e).replace(/\s+/g, " ").slice(0, 260);

// Statuses after which a transaction will not change any more.
const TERMINAL = new Set(["FINALIZED", "CANCELED", "UNDETERMINED"]);

let installed = null;
// Installs the guarded fetch once per process and returns the guard.
export function installRpcGuard(rpcUrl, options = {}) {
  if (installed) {
    if (installed.rpcUrl !== rpcUrl) throw new Error("the RPC guard is already installed for another URL");
    return installed.guard;
  }
  const guard = createRateGuard({
    minIntervalMs: Number(process.env.RPC_MIN_INTERVAL_MS || options.minIntervalMs || 2500),
    maxPerMinute: Number(process.env.RPC_MAX_PER_MINUTE || options.maxPerMinute || 24),
  });
  globalThis.fetch = guardedFetch(globalThis.fetch.bind(globalThis), rpcUrl, guard);
  installed = { rpcUrl, guard };
  return guard;
}

export function createStudioChain({ rpcUrl = process.env.RPC_URL || DEFAULT_RPC, contract = null, pollMs = Number(process.env.POLL_MS || 10000), waitMs = Number(process.env.WAIT_MINUTES || 20) * 60000 } = {}) {
  const guard = installRpcGuard(rpcUrl);
  const clients = new Map();
  const clientFor = (key) => {
    if (!clients.has(key)) clients.set(key, createClient({ chain: studionet, endpoint: rpcUrl, account: createAccount(key) }));
    return clients.get(key);
  };
  let reader = null;
  const readClient = () => (reader ||= clientFor(generatePrivateKey()));
  const convert = (args) => (args || []).map((a) => (isAddressArg(a) ? new CalldataAddress(hexToBytes(a.$address)) : a));
  const failIfTripped = (e) => { if (guard.tripped) throw new RateLimitError(guard.tripped); if (e) throw e; };

  async function rpc(method, params) {
    const r = await fetch(rpcUrl, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method, params }) });
    const j = await r.json();
    if (j.error) throw new Error(`${method}: ${JSON.stringify(j.error).slice(0, 200)}`);
    return j.result;
  }

  async function txInfo(hash) {
    const t = await readClient().getTransaction({ hash });
    return { tx: hash, status: t.statusName, consensus: t.result_name, execution: t.txExecutionResultName, to_address: t.to_address };
  }

  async function fees(client, request, expectRefusal) {
    // Fee-aware: simulate the call. If the simulation refuses, fall back to
    // the default estimate and say so in the record.
    try {
      const est = await client.estimateTransactionFeesForWrite(request);
      return { fees: pickFees(est), feeSource: "simulated", simulationRefused: false };
    } catch (e) {
      failIfTripped();
      const simulation = shortError(e);
      const est = await client.estimateTransactionFees().catch((e2) => failIfTripped(e2));
      return { fees: pickFees(est), feeSource: "default", simulationRefused: true, simulation, expectRefusal: Boolean(expectRefusal) };
    }
  }

  const chain = {
    rpcUrl, guard, explorer: EXPLORER,
    contract,
    at: (address) => createStudioChain({ rpcUrl, contract: address, pollMs, waitMs }),
    newAccount() { const key = generatePrivateKey(); return { key, address: createAccount(key).address }; },
    addressOf: (key) => createAccount(key).address,
    fund: (address, gen) => rpc("sim_fundAccount", [address, gen * 1e18]),
    balance: async (address) => BigInt(await rpc("eth_getBalance", [address, "latest"])),
    nonce: async (address) => Number(BigInt(await rpc("eth_getTransactionCount", [address, "pending"]))),
    async read(fn, args = []) {
      try { return await readClient().readContract({ address: chain.contract, functionName: fn, args: convert(args) }); }
      catch (e) { failIfTripped(e); }
    },
    async readJson(fn, args = []) { const raw = await chain.read(fn, args); return raw ? JSON.parse(raw) : null; },
    async send({ key, fn, args = [], value = 0n, expectRefusal = false }) {
      const client = clientFor(key);
      const request = { address: chain.contract, functionName: fn, args: convert(args), value: BigInt(value) };
      const f = await fees(client, request, expectRefusal);
      try {
        const hash = await client.writeContract({ ...request, fees: f.fees });
        const { fees: _fees, ...meta } = f;
        return { hash, ...meta };
      } catch (e) { failIfTripped(e); }
    },
    async deploy({ key, code, args = [] }) {
      const client = clientFor(key);
      try {
        const est = await client.estimateTransactionFees();
        return { hash: await client.deployContract({ code, args: convert(args), fees: pickFees(est) }), feeSource: "default" };
      } catch (e) { failIfTripped(e); }
    },
    // Reads the transaction every `pollMs` until it is final. Never re-sends.
    async wait(hash) {
      const deadline = Date.now() + waitMs;
      let last = null;
      for (;;) {
        try { last = await txInfo(hash); } catch (e) { failIfTripped(); last = last || { tx: hash, status: "UNKNOWN", readError: shortError(e) }; }
        if (last && TERMINAL.has(last.status)) return last;
        if (Date.now() > deadline) {
          throw new PendingError(`Transaction ${hash} is still ${last ? last.status : "unread"} after ${Math.round(waitMs / 60000)} minutes. `
            + "Nothing was re-sent. Run the same command again later: it will confirm this transaction and continue.");
        }
        await sleep(pollMs);
      }
    },
  };
  return chain;
}
