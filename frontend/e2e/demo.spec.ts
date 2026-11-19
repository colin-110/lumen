import { expect, test } from "@playwright/test";
import { ask, DEMO_EMAIL, signInAsDemo } from "./helpers";

test("@smoke signed-out visitors are sent to the login page", async ({ page }) => {
  await page.goto("/");
  await expect(page).toHaveURL(/\/login/);
});

test("@smoke the login form is pre-filled and signs in with one click", async ({ page }) => {
  await signInAsDemo(page);
});

test("@smoke a question streams a cited answer with a figure check", async ({ page }) => {
  await signInAsDemo(page);
  const answer = await ask(page, "What is the hotel cap in London?");

  await expect(answer).toContainText("260");
  await expect(page.getByRole("button", { name: /acme-travel-policy/ }).last()).toBeVisible();
  await expect(page.getByText(/match the cited sources|not found in the cited source/).last()).toBeVisible();
});

test("naming two documents compares them automatically", async ({ page }) => {
  await signInAsDemo(page);
  const answer = await ask(page, "Does the Northwind invoice match the services agreement?");

  await expect(page.getByText(/Comparing .*northwind/i).last()).toBeVisible();
  await expect(answer).toContainText("4,500");
  await expect(answer).toContainText("4,200");
});

test("a document can be uploaded, indexed, cited and deleted", async ({ page }) => {
  await signInAsDemo(page);
  const name = `e2e-${Date.now()}.txt`;
  const code = String(Date.now() % 100000).padStart(5, "7");
  const fact = `The access code is ${code}.`;

  await page.goto("/documents");
  await page.locator('input[type="file"]').setInputFiles({
    name,
    mimeType: "text/plain",
    buffer: Buffer.from(`E2E TEST DOCUMENT\n\n${fact}\n`),
  });
  const row = page.locator("div.rounded-2xl", { hasText: name }).last();
  await expect(row.getByText("Ready")).toBeVisible({ timeout: 90_000 });

  await page.goto("/");
  const answer = await ask(page, `What is the access code in ${name}?`);
  await expect(answer).toContainText(code);

  await page.goto("/documents");
  page.once("dialog", (d) => d.accept());
  await page.getByRole("button", { name: `Delete ${name}` }).click();
  // Scoped to the document row: the sidebar's conversation title still (correctly)
  // contains the filename, because the question named it.
  await expect(page.getByRole("button", { name: `Delete ${name}` })).toHaveCount(0);
});

test("a new account starts with its own empty library", async ({ page }) => {
  const id = Date.now();
  await page.goto("/register");
  await page.getByPlaceholder("Ada Lovelace").fill("E2E Tester");
  await page.getByPlaceholder("Acme Corp").fill(`E2E Org ${id}`);
  await page.getByPlaceholder("you@company.com").fill(`e2e-${id}@example.com`);
  await page.getByPlaceholder("At least 8 characters").fill("correct-horse-battery");
  await page.getByRole("button", { name: "Create account" }).click();

  await expect(page).not.toHaveURL(/register/);
  await page.goto("/documents");
  await expect(page.getByText("No documents yet")).toBeVisible();
  await expect(page.getByText(DEMO_EMAIL)).toHaveCount(0);
});
