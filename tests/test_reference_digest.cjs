const assert = require("node:assert/strict");
const test = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const crypto = require("node:crypto");
const hashwasm = require("../web/vendor/sha256.umd.min.js");

const runWorker = async (contents) => {
  const result = [];
  const self = { postMessage: (message) => result.push(message) };
  const script = fs.readFileSync(path.join(__dirname, "../web/reference_digest_worker.js"), "utf8");
  vm.runInNewContext(script, { self, importScripts: () => {}, hashwasm, Uint8Array });
  await self.onmessage({ data: { file: new Blob([contents]) } });
  return result[0].sha256;
};

test("worker matches standard SHA-256 vectors", async () => {
  assert.equal(await runWorker(""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
  assert.equal(await runWorker("abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});

test("worker hashes every byte across chunk boundaries", async () => {
  const data = Buffer.alloc(2 * 1024 * 1024 + 17, 210);
  data.write("boundary", 1024 * 1024 - 4);
  assert.equal(await runWorker(data), crypto.createHash("sha256").update(data).digest("hex"));
});
