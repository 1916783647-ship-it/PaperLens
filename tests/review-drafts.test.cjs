const {test} = require("node:test");
const assert = require("node:assert/strict");
const {ReviewDraftStore} = require("../paperlens/static/review-drafts.js");
function storage() {
  const items = new Map();
  return {get length(){return items.size;}, key(i){return [...items.keys()][i];},
    getItem(k){return items.get(k) ?? null;}, setItem(k,v){items.set(k,v);}, removeItem(k){items.delete(k);}};
}
test("draft restores after new instance and clears after formal save", () => {
  const disk = storage();
  const store = new ReviewDraftStore(() => disk);
  const draft = {actor:"核对员",reason:"尚未保存",decision:"uncertain",revision:2,evidence_signature:"versioned"};
  assert.equal(store.put("run/match",draft),true);
  const reopened = new ReviewDraftStore(() => disk).load();
  assert.equal(reopened.get("run/match").reason,draft.reason);
  assert.equal(store.remove("run/match"),true);
  assert.equal(new ReviewDraftStore(() => disk).load().size,0);
});
test("storage failure does not claim a durable backup", () => {
  const store = new ReviewDraftStore(() => {throw Error("denied");});
  assert.equal(store.load().size,0);
  assert.equal(store.put("x",{}),false);
  assert.match(store.error,/失败/);
});
test("corrupt drafts ignored without deleting original", () => {
  const disk = storage(); disk.setItem("paperlens.imageDraft.v1/x","invalid");
  const store = new ReviewDraftStore(() => disk);
  assert.equal(store.load().size,0); assert.equal(disk.length,1);
});
