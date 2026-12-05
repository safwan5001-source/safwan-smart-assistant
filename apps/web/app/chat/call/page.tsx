import type { Metadata } from "next";
import CallScreen from "@/features/call/call-screen";

// B8-3: the realtime voice call. Its own route so the one extra connection it needs (the provider's call endpoint) is allowed ONLY here
// (next.config.ts), never site-wide. Nothing links here unless the engine status says `voice_call` is on.
export const metadata: Metadata = { title: "مكالمة فورية" };
export default function Page() {
  return <CallScreen />;
}
