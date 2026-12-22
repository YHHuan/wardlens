// Offline, self-contained password protection for a user-held OpenRouter key.
// Format WLKEY1. + base64(salt[16] || iv[12] || AES-GCM ciphertext and tag).
(function (root) {
  "use strict";
  const prefix = "WLKEY1.";
  const encode = value => new TextEncoder().encode(value);
  const valid = key => /^sk-or-[A-Za-z0-9_-]{24,506}$/.test(key);
  async function keyFor(password, salt) {
    if (!root.crypto?.subtle) throw new Error("這個瀏覽器不支援本機金鑰加密。");
    const bytes = encode(password);
    try {
      const base = await root.crypto.subtle.importKey("raw", bytes, "PBKDF2", false, ["deriveKey"]);
      return await root.crypto.subtle.deriveKey(
        {name:"PBKDF2", hash:"SHA-256", salt, iterations:600000},
        base, {name:"AES-GCM", length:256}, false, ["encrypt","decrypt"]);
    } finally { bytes.fill(0); }
  }
  function options(iv) {
    return {name:"AES-GCM", additionalData:encode(prefix), iv, tagLength:128};
  }
  async function seal(key, password) {
    if (!valid(key)) throw new Error("請貼上完整的 OpenRouter API key。");
    if ([...password.trim()].length < 14 || password.length > 256 || /^\d+$/.test(password.trim()))
      throw new Error("請用至少 14 字的獨立通關片語，不能全是數字。");
    if (!root.crypto?.subtle) throw new Error("這個瀏覽器不支援本機金鑰加密。");
    const salt = root.crypto.getRandomValues(new Uint8Array(16));
    const iv = root.crypto.getRandomValues(new Uint8Array(12));
    const secret = await keyFor(password, salt);
    const bytes = encode(key);
    try {
      const data = new Uint8Array(await root.crypto.subtle.encrypt(options(iv), secret, bytes));
      return prefix + btoa(String.fromCharCode(...salt, ...iv, ...data));
    } finally { bytes.fill(0); }
  }
  async function open(text, password) {
    if (!/^WLKEY1\.[A-Za-z0-9+/]{98,744}={0,2}$/.test(text) || password.length > 256)
      throw new Error("請選擇 WardLens 加密金鑰檔。");
    try {
      const raw = text.slice(prefix.length);
      const data = Uint8Array.from(atob(raw), ch => ch.charCodeAt(0));
      if (data.length < 74 || data.length > 556 || btoa(String.fromCharCode(...data)) !== raw) throw new Error();
      const key = await keyFor(password, data.subarray(0,16));
      const secret = new Uint8Array(await root.crypto.subtle.decrypt(options(data.subarray(16,28)), key, data.subarray(28)));
      try {
        const value = new TextDecoder("utf-8", {fatal:true}).decode(secret);
        if (!valid(value)) throw new Error();
        return value;
      } finally { secret.fill(0); }
    } catch (_) { throw new Error("解鎖失敗。請核對通關片語、檔案及瀏覽器加密支援。"); }
  }
  if (typeof module !== "undefined") module.exports = {seal, open};
  else root.WardKeyFile = Object.freeze({seal, open});
})(globalThis);
