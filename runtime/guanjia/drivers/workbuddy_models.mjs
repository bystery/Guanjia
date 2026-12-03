import { readFile, readdir } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

async function readJson(path) {
  return JSON.parse(await readFile(path, "utf8"));
}

async function readCatalogs(request) {
  const root = process.env.DSH_HOME || join(homedir(), ".dsh");
  const profile = process.env.GUANJIA_DSH_PROFILE || "desktop";
  const lib = join(root, "profiles", profile, "node_modules", "dsh-connect-workbuddy", "lib");
  const chunks = (await readdir(lib)).filter(name => /^host-heartbeat-.*\.js$/.test(name));
  if (chunks.length !== 1) throw new Error("Unrecognized DSH WorkBuddy installation");
  const mod = await import(pathToFileURL(join(lib, chunks[0])));
  const Client = Object.values(mod).find(value => typeof value === "function"
    && value.name === "WorkBuddyUpstreamClient");
  const parseAuth = Object.values(mod).find(value => typeof value === "function"
    && value.name === "parseWorkBuddyAuth");
  if (!Client || !parseAuth) throw new Error("Unsupported DSH WorkBuddy API");
  const vault = join(root, "workbuddy-vault", request.region);
  const credentials = await Promise.all((await readdir(vault))
    .filter(name => name.endsWith(".json"))
    .map(async name => {
      const path = join(vault, name);
      try {
        return parseAuth(await readFile(path, "utf8"), path);
      } catch {
        return undefined;
      }
    }));
  const client = new Client();
  return Promise.all(request.configPaths.map(async path => {
    try {
      const config = await readJson(path);
      const token = config.authentication?.attributes?.token;
      const credential = token && credentials.find(item => item?.accessToken === token);
      if (!credential) return { status: "identity_unverified" };
      const models = await client.fetchModels(credential, AbortSignal.timeout(6500));
      return { status: "verified", models: models.map(model => ({
        id: model.id,
        name: model.name,
        creditMultiplier: model.creditMultiplier ?? null,
        reasoning: model.reasoning ?? null,
        promotions: model.promos ?? [],
      })) };
    } catch (error) {
      return { status: "catalog_unavailable", error: error.message };
    }
  }));
}

try {
  let input = "";
  for await (const chunk of process.stdin) input += chunk;
  const request = JSON.parse(input);
  const entries = await readCatalogs(request);
  process.stdout.write(JSON.stringify({ entries }));
} catch (error) {
  process.stderr.write(error.stack + "\n");
  process.exitCode = 1;
}
