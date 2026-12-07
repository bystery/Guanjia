import { readFile, readdir } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

async function readJson(path) {
  return JSON.parse(await readFile(path, "utf8"));
}

async function readPackageVersion(pkgDir) {
  try {
    const pkg = await readJson(join(pkgDir, "package.json"));
    return typeof pkg?.version === "string" && pkg.version ? pkg.version : "unknown";
  } catch (error) {
    if (error?.code !== "ENOENT" && !(error instanceof SyntaxError)) throw error;
    return "unknown";
  }
}

async function readCatalogs(request) {
  const root = process.env.DSH_HOME || join(homedir(), ".dsh");
  const profile = process.env.GUANJIA_DSH_PROFILE || "desktop";
  const pkgDir = join(root, "profiles", profile, "node_modules", "dsh-connect-workbuddy");
  const lib = join(pkgDir, "lib");
  const version = await readPackageVersion(pkgDir);
  const chunks = (await readdir(lib)).filter(name => /^host-heartbeat-.*\.js$/.test(name));
  if (chunks.length !== 1) {
    throw new Error(
      `Unrecognized DSH WorkBuddy installation at ${lib} (version=${version}, `
      + `matched host-heartbeat-*.js chunks=${chunks.length}: ${chunks.join(", ") || "none"})`
    );
  }
  const chunkPath = join(lib, chunks[0]);
  const mod = await import(pathToFileURL(chunkPath));
  const Client = Object.values(mod).find(value => typeof value === "function"
    && value.name === "WorkBuddyUpstreamClient");
  const parseAuth = Object.values(mod).find(value => typeof value === "function"
    && value.name === "parseWorkBuddyAuth");
  if (!Client || !parseAuth) {
    const missing = [!Client && "WorkBuddyUpstreamClient", !parseAuth && "parseWorkBuddyAuth"].filter(Boolean);
    throw new Error(
      `Unsupported DSH WorkBuddy API in ${chunkPath} (version=${version}): `
      + `missing [${missing.join(", ")}], exports=[${Object.keys(mod).slice(0, 12).join(", ")}]`
    );
  }
  const vault = join(root, "workbuddy-vault", request.region);
  const credentials = await Promise.all((await readdir(vault))
    .filter(name => name.endsWith(".json"))
    .map(async name => {
      const path = join(vault, name);
      try {
        return parseAuth(await readFile(path, "utf8"), path);
      } catch (error) {
        process.stderr.write(
          `[workbuddy_models] failed to parse vault entry ${path} (version=${version}): `
          + `${error?.name || "Error"}: ${error?.message || error}\n`
        );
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
      return {
        status: "catalog_unavailable",
        error: error?.name && error.name !== "Error" ? `${error.name}: ${error.message}` : error.message,
      };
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
