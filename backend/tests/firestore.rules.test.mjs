import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { initializeTestEnvironment, assertFails, assertSucceeds } from "@firebase/rules-unit-testing";
import firebase from "firebase/compat/app";
import "firebase/compat/firestore";

const serverTimestamp = () => firebase.firestore.FieldValue.serverTimestamp();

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

await assertSucceeds(alice.collection("users").doc("alice").update({
  display_name: "Alice",
  username: "alice_1",
  username_lower: "alice_1",
  bio: "Hello",
  country: "es",
  city: "Madrid",
  currency: "EUR",
  is_creator: true,
  updated_at: serverTimestamp(),
}));
await assertFails(alice.collection("users").doc("alice").update({ role: "admin" }));
await assertFails(alice.collection("users").doc("alice").update({ isBanned: true }));
await assertFails(alice.collection("users").doc("alice").update({ banned: true }));
await assertFails(alice.collection("users").doc("alice").update({ photo_url: "https://cdn.example/a.jpg" }));
await assertFails(alice.collection("users").doc("alice").update({ followers_count: 100 }));
await assertFails(stranger.collection("users").doc("alice").update({ display_name: "Bob" }));

const carol = testEnv.authenticatedContext("carol").firestore();
await assertSucceeds(carol.collection("users").doc("carol").set({
  uid: "carol",
  email: "carol@example.com",
  display_name: "Carol",
  username: "carol",
  username_lower: "carol",
  photo_url: "",
  bio: "",
  country: "es",
  city: "",
  currency: "EUR",
  role: "user",
  is_creator: false,
  is_verified: false,
  seller_verified: false,
  followers_count: 0,
  following_count: 0,
  reels_count: 0,
  sell_items_count: 0,
  total_likes: 0,
  rating_average: 0,
  rating_count: 0,
  trust_level: "new_seller",
  created_at: serverTimestamp(),
  updated_at: serverTimestamp(),
}));
await assertFails(carol.collection("users").doc("carol2").set({
  uid: "carol2",
  role: "admin",
  premium: true,
}));

await testEnv.withSecurityRulesDisabled(async (context) => {
  const db = context.firestore();
  await db.collection("users").doc("bob").set({
    followers_count: 1,
    following_count: 0,
    email: "bob@example.com",
  });
  await db.collection("users").doc("alice").set({
    following_count: 0,
    premium: false,
    email: "alice@example.com",
  }, { merge: true });
});

await assertSucceeds(alice.collection("user_follows").doc("alice_sam").set({
  id: "alice_sam",
  follower_id: "alice",
  creator_id: "sam",
  created_at: serverTimestamp(),
}));
await assertSucceeds(alice.runTransaction(async (transaction) => {
  const followRef = alice.collection("user_follows").doc("alice_bob");
  transaction.set(followRef, {
    id: "alice_bob",
    follower_id: "alice",
    creator_id: "bob",
    created_at: serverTimestamp(),
  });
  transaction.set(alice.collection("users").doc("bob"), {
    followers_count: 2,
    updated_at: serverTimestamp(),
  }, { merge: true });
  transaction.set(alice.collection("users").doc("alice"), {
    following_count: 1,
    updated_at: serverTimestamp(),
  }, { merge: true });
}));
await assertSucceeds(stranger.collection("user_follows").doc("alice_bob").get());
await assertFails(carol.collection("user_follows").doc("alice_bob").get());
await assertSucceeds(alice.collection("user_follows").doc("alice_bob").get());
await assertFails(stranger.collection("user_follows").doc("bob_alice").set({
  id: "bob_alice",
  follower_id: "alice",
  creator_id: "bob",
  created_at: serverTimestamp(),
}));
await assertFails(alice.collection("user_follows").doc("alice_alice").set({
  id: "alice_alice",
  follower_id: "alice",
  creator_id: "alice",
  created_at: serverTimestamp(),
}));

const conversation = {
  id: "alice_bob_reel1",
  buyer_id: "alice",
  creator_id: "bob",
  reel_id: "reel1",
  reel_title: "Shoes",
  last_message: "",
  last_message_at: serverTimestamp(),
  created_at: serverTimestamp(),
  updated_at: serverTimestamp(),
  participants: ["alice", "bob"],
};
await assertSucceeds(alice.collection("conversations").doc("alice_bob_reel1").set(conversation));
await assertSucceeds(stranger.collection("conversations").doc("alice_bob_reel1").get());
await assertFails(carol.collection("conversations").doc("alice_bob_reel1").get());
await assertFails(stranger.collection("conversations").doc("bob_alice_reel1").set({
  ...conversation,
  id: "bob_alice_reel1",
  buyer_id: "alice",
}));
await assertSucceeds(alice.collection("conversations").doc("alice_bob_reel1").update({
  last_message: "Hola",
  last_message_at: serverTimestamp(),
  updated_at: serverTimestamp(),
}));
await assertFails(alice.collection("conversations").doc("alice_bob_reel1").update({
  participants: ["alice", "carol"],
}));

await assertSucceeds(alice.collection("messages").doc("m1").set({
  id: "m1",
  conversation_id: "alice_bob_reel1",
  sender_id: "alice",
  receiver_id: "bob",
  text: "Hola",
  type: "text",
  read: false,
  created_at: serverTimestamp(),
}));
await assertFails(stranger.collection("messages").doc("m2").set({
  id: "m2",
  conversation_id: "alice_bob_reel1",
  sender_id: "alice",
  receiver_id: "bob",
  text: "Spoofed",
  type: "text",
  read: false,
  created_at: serverTimestamp(),
}));
await assertSucceeds(
  alice.collection("messages").where("conversation_id", "==", "alice_bob_reel1").get(),
);
await assertFails(
  carol.collection("messages").where("conversation_id", "==", "alice_bob_reel1").get(),
);
await assertFails(alice.collection("ads").doc("banner1").set({
  title: "Sale",
  isActive: true,
}));
await assertFails(guest.collection("ads").doc("banner1").get());

await testEnv.cleanup();
console.log("firestore rules emulator tests passed");
