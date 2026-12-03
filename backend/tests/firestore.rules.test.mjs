import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { initializeTestEnvironment, assertFails, assertSucceeds } from "@firebase/rules-unit-testing";

const rulesPath = process.env.RULES_PATH || resolve(process.cwd(), "../firestore.rules");
const rules = readFileSync(rulesPath, "utf8");

const testEnv = await initializeTestEnvironment({
  projectId: "ofertix-rules-test",
  firestore: { rules },
});

const alice = testEnv.authenticatedContext("alice").firestore();
const stranger = testEnv.authenticatedContext("bob").firestore();
const guest = testEnv.unauthenticatedContext().firestore();

await testEnv.withSecurityRulesDisabled(async (context) => {
  const db = context.firestore();
  await db.collection("products").doc("p1").set({ name: "Phone", visibleToUsers: true });
  await db.collection("users").doc("alice").set({ premium: false, email: "alice@example.com" });
  await db.collection("price_alerts").doc("a1").set({ userId: "alice", productId: "p1" });
  await db.collection("favorites").doc("f1").set({ userId: "alice", productId: "p1" });
});

await assertSucceeds(guest.collection("products").doc("p1").get());
await assertFails(guest.collection("products").doc("p2").set({ name: "Injected" }));
await assertFails(alice.collection("users").doc("alice").update({ premium: true }));
await assertFails(alice.collection("users").doc("alice").update({ isAdmin: true }));
await assertSucceeds(alice.collection("price_alerts").doc("a1").get());
await assertFails(stranger.collection("price_alerts").doc("a1").get());
await assertFails(alice.collection("price_alerts").doc("a2").set({ userId: "alice", productId: "p1" }));
await assertFails(alice.collection("favorites").doc("f2").set({ userId: "alice", productId: "p9" }));
await assertFails(alice.collection("users").doc("bob").get());

await testEnv.withSecurityRulesDisabled(async (context) => {
  await context.firestore().collection("user_blocks").doc("alice_bob").set({
    blockerId: "alice",
    blockedUserId: "bob",
  });
});
await assertSucceeds(alice.collection("user_blocks").doc("alice_bob").get());
await assertFails(stranger.collection("user_blocks").doc("alice_bob").get());
await assertFails(alice.collection("user_blocks").doc("alice_sam").set({
  blockerId: "alice",
  blockedUserId: "sam",
}));

await testEnv.cleanup();
console.log("firestore rules emulator tests passed");
