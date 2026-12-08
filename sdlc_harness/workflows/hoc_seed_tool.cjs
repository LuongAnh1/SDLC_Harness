// Loaded inside the Playwright worker. The Harness owns the database and executes the pinned seed.
async function post(url, token) {
  const response = await fetch(url, { method: "POST", headers: { "X-SDLC-Token": token } });
  if (!response.ok) throw new Error("Harness seed tool: " + response.status + " " + await response.text());
  return response.json();
}

exports.openSeedDatabase = async function openSeedDatabase() {
  const url = process.env.SDLC_SEED_URL;
  const token = process.env.SDLC_SEED_TOKEN;
  const db = await post(url + "/open", token);
  return {
    apiUrl: db.apiUrl,
    reseed: () => post(db.controlUrl + "/reseed", db.token),
    close: () => post(url + "/close/" + db.id, token),
  };
};
