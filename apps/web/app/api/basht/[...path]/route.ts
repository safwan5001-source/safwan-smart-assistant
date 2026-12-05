import { handleBashtChat } from "@/server/basht-chat";

// Never cached, evaluated per request (reads environment at runtime, not at build time).
export const dynamic = "force-dynamic";
export const runtime = "nodejs";
// The realtime call's `start` waits up to 50 s for the engine and a consult `tool` up to 105 s (server/basht-voice-call.ts): the function must be allowed to live that long.
// A ceiling only (no route is slower because of it); the platform plan must allow it (see docs/hq/B8-3-IMPLEMENTATION.md).
export const maxDuration = 120;

type Ctx = { params: Promise<{ path: string[] }> };
const handler = async (req: Request, ctx: Ctx) => handleBashtChat(req, (await ctx.params).path);
export { handler as GET, handler as POST, handler as DELETE };
