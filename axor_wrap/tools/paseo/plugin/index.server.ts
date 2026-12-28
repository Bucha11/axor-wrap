// axor's plugin for Paseo (axor-wrap tools connect paseo).
//
// Every agent Paseo opens gets AXOR_LAUNCHER=paseo in its environment, so its
// sessions say Paseo started them, and axor's work tools (the MCP server
// axor_work: axor_submit, axor_wait, ...), so it can hand work to the factory
// of its repository. Neither is given to axor's own provider, nor to a history
// open, nor to a provider that takes no MCP servers.
import type { PluginServerContext } from "@getpaseo/plugin/server";
import { AXOR } from "./server/axor";

export default function contribute(server: PluginServerContext) {
  server.addHook("agent.open.before", async ({ request }) => {
    const env = { ...request.env, AXOR_LAUNCHER: AXOR.launcher };
    if (
      request.provider === AXOR.provider ||
      request.purpose === "history" ||
      !request.capabilities.mcpServers
    ) {
      return { ...request, env };
    }
    return {
      ...request,
      env,
      mcpServers: {
        ...request.mcpServers,
        [AXOR.mcpName]: { type: "stdio" as const, command: AXOR.command, args: [...AXOR.args] },
      },
    };
  });
  return () => {};
}
