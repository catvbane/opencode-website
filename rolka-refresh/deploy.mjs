import fs from "node:fs";
import path from "node:path";
import ftp from "basic-ftp";

const host = process.env.BEGET_FTP_HOST;
const user = process.env.BEGET_FTP_USER;
const password = process.env.BEGET_FTP_PASSWORD;
const slug = process.env.ROLKA_SLUG || "koster-492fa59a86026af1";
const statePath = process.argv[2];

if (!host || !user || !password || !statePath) {
  throw new Error("Missing FTPS credentials or state path");
}
if (!fs.existsSync(statePath)) {
  throw new Error(`Missing state file: ${statePath}`);
}

const client = new ftp.Client(45000);
client.ftp.verbose = false;
try {
  await client.access({
    host,
    user,
    password,
    secure: true,
    secureOptions: { rejectUnauthorized: false },
  });
  await client.cd("/");
  await client.ensureDir(`/${slug}`);
  await client.cd(`/${slug}`);
  await client.uploadFrom(statePath, "state.json");
  console.log(JSON.stringify({ ok: true, remoteDir: `/${slug}`, file: "state.json" }));
} finally {
  client.close();
}
