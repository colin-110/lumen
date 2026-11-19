import { expect, type Page } from "@playwright/test";

export const DEMO_EMAIL = process.env.E2E_DEMO_EMAIL ?? "demo@lumen.dev";

/** Sign in the way a visitor does: the form arrives pre-filled, they click once. */
export async function signInAsDemo(page: Page) {
  await page.goto("/login");
  await expect(page.getByPlaceholder("you@company.com")).toHaveValue(DEMO_EMAIL);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page).toHaveURL(/\/(\?.*)?$/);
  await expect(page.getByPlaceholder("Ask anything about your organization's documents…")).toBeVisible();
}

/** Send a question and wait until the answer has finished streaming. */
export async function ask(page: Page, question: string) {
  const box = page.getByPlaceholder("Ask anything about your organization's documents…");
  const before = await page.locator(".prose-chat").count();
  await box.fill(question);
  await box.press("Enter");
  // The send button comes back once streaming ends.
  await expect(page.getByRole("button", { name: "Stop generating" })).toBeHidden({ timeout: 90_000 });
  await expect(page.locator(".prose-chat")).toHaveCount(before + 1);
  return page.locator(".prose-chat").last();
}
