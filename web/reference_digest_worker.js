/* hash-wasm 4.12.0, MIT. See vendor/hash-wasm.LICENSE. */
importScripts("vendor/sha256.umd.min.js");

self.onmessage = async ({ data }) => {
  try {
    const hash = await hashwasm.createSHA256();
    const file = data.file;
    for (let offset = 0; offset < file.size; offset += 1024 * 1024) {
      hash.update(new Uint8Array(await file.slice(offset, offset + 1024 * 1024).arrayBuffer()));
    }
    self.postMessage({ sha256: hash.digest("hex") });
  } catch (_) {
    self.postMessage({ error: "无法读取参考图内容。" });
  }
};
