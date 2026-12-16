"use strict";

class ReviewDraftStore {
  constructor(getStorage) { this.getStorage = getStorage; this.prefix = "paperlens.imageDraft.v1/"; this.error = ""; }
  load() {
    const result = new Map();
    try {
      const storage = this.getStorage();
      for (let i = 0; i < storage.length; i++) {
        const key = storage.key(i);
        if (!key?.startsWith(this.prefix)) continue;
        try {
          const item = JSON.parse(storage.getItem(key));
          if (Number.isInteger(item.revision) && item.revision > 0 &&
              typeof item.actor === "string" && item.actor.length <= 80 &&
              typeof item.reason === "string" && item.reason.length <= 4000 &&
              ["", "reasonable_reuse", "retain_concern", "uncertain"].includes(item.decision)) {
            result.set(key.slice(this.prefix.length), item);
          }
        } catch (_) { this.error = "部分草稿备份无法读取，原备份未删除。"; }
      }
    } catch (_) { this.error = "本机草稿备份不可用，请及时点击保存复核意见。"; }
    return result;
  }
  put(key, value) {
    try { this.getStorage().setItem(this.prefix + key, JSON.stringify({...value, backed_up_at: new Date().toISOString()})); return true; }
    catch (_) { this.error = "本机草稿备份失败，请及时点击保存复核意见。"; return false; }
  }
  remove(key) {
    try { this.getStorage().removeItem(this.prefix + key); return true; }
    catch (_) { this.error = "草稿备份未能清除；再次打开时请核对是否为旧内容。"; return false; }
  }
}
if (typeof module !== "undefined") module.exports = {ReviewDraftStore};
