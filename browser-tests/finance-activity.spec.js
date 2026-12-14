const {expect, test} = require("@playwright/test")

// Run against the isolated database created by seed_finance_demo, never a live account.
const base = process.env.FINANCE_DEMO_URL

test.describe("finance demo", () => {
    test.skip(!base, "Set FINANCE_DEMO_URL and seed a separate finance-demo database")
    test.describe.configure({mode: "serial"})

    test.beforeEach(async ({page}) => {
        await page.goto(`${base}/accounts/login/`)
        await page.locator('[name="login"]').fill("finance-demo@example.test")
        await page.locator('[name="password"]').fill(process.env.FINANCE_DEMO_PASSWORD || "local-demo-only")
        await page.locator('button[type="submit"]').click()
        await page.waitForURL("**/budgets/")
    })

    test("reports separate contributions, savings spending, progress and shortfalls", async ({page}) => {
        await page.goto(`${base}/budgets/2026?ytd=1`)
        const repair = page.locator("tbody tr").filter({has: page.getByRole("link", {name: "Home repair", exact: true})})
        await expect(repair).toContainText("15%")
        await expect(repair).toContainText("$480")
        await expect(page.locator("tbody tr").filter({has: page.getByRole("link", {name: "Shortfall", exact: true})})).toContainText("shortfall")
        await expect(page.getByRole("heading", {name: "Total spent", exact: true})).toBeVisible()
        await expect(page.getByRole("heading", {name: "Added to savings", exact: true})).toBeVisible()
        await expect(page.locator(".yearly-budget-table tbody")).toContainText("50.00 above plan")
        await expect(page.locator(".yearly-budget-table tbody")).toContainText("125%")
        await expect(page.locator(".yearly-budget-table tbody")).toContainText("No plan")
        await page.addStyleTag({content: "#djDebug { display: none !important; }"})
        await page.screenshot({path: "/tmp/pr2b-yearly.png", fullPage: true})
        await page.goto(`${base}/budgets/2026/1`)
        await expect(page.getByText("Full-year fund balance", {exact: true})).toHaveCount(0)
        await expect(page.locator(".budget-categories, .data-grid").filter({hasText: "Home repair"}).first()).toContainText("15%")
        await expect(page.locator(".activity-detail").first()).toHaveCSS("display", "block")
        await page.setViewportSize({width: 390, height: 844})
        await page.addStyleTag({content: "#djDebug { display: none !important; }"})
        await page.screenshot({path: "/tmp/pr2b-monthly-mobile.png", fullPage: true})
    })

    test("budget summaries keep complete rows at desktop and mobile widths", async ({page}) => {
        for (const [width, expectedRows] of [[1076, [4, 4]], [390, [2, 2, 2, 2]]]) {
            await page.setViewportSize({width, height: 844})
            await page.goto(`${base}/budgets/2026/1`)
            const monthlySummary = page.getByRole("region", {name: "Complete monthly summary"})
            const rows = await monthlySummary.getByRole("article").evaluateAll(cards => {
                const counts = new Map()
                for (const card of cards) {
                    counts.set(card.offsetTop, (counts.get(card.offsetTop) || 0) + 1)
                }
                return Array.from(counts.values())
            })
            expect(rows).toEqual(expectedRows)

            await page.goto(`${base}/budgets/2026?ytd=1`)
            const fundBalance = page.getByRole("article").filter({
                has: page.getByRole("heading", {name: "Full-year fund balance", exact: true}),
            })
            const fundRows = await fundBalance.locator("span").evaluateAll(values => values.map(value => value.offsetTop))
            expect(fundRows).toHaveLength(3)
            expect(new Set(fundRows).size).toBe(1)
        }
    })

    test("invalid savings amounts show an inline error and keep the receipt editable", async ({page}) => {
        await page.goto(`${base}/budgets/2026/1`)
        await page.getByRole("button", {name: "+ Add purchase", exact: true}).first().click()
        const modal = page.locator("#modal-content")
        await modal.locator('[name="form-0-date"]').fill("2026-01-20")
        await modal.locator('[name="form-0-amount"]').fill("0")
        await modal.locator('[name="form-0-category"]').selectOption({label: "Home repair"})
        await modal.locator('[name="form-0-activity_kind"]').selectOption("contribution")
        await modal.locator('button[type="submit"]').click()
        await expect(modal).toContainText("Enter a savings amount greater than zero.")
        await expect(modal.locator("form")).toHaveCount(1)
        await expect(modal.locator('[name="form-0-activity_kind"]')).toHaveValue("contribution")
        await modal.locator("#add-form").click()
        await expect(modal.locator('[name="form-1-activity_kind"]')).toBeVisible()
    })

    test("receipt savings choice is explicit, validated, and retained on row cloning", async ({page}) => {
        await page.goto(`${base}/budgets/2026/1`)
        await page.getByRole("button", {name: "+ Add purchase", exact: true}).first().click()
        const modal = page.locator("#modal-content")
        await modal.locator('[name="form-0-date"]').fill("2026-01-20")
        await modal.locator('[name="form-0-item"]').fill("Browser savings purchase")
        await modal.locator('[name="form-0-amount"]').fill("10")
        await modal.locator('[name="form-0-category"]').selectOption({label: "Home repair"})
        await expect(modal.locator('[name="form-0-activity_kind"]')).toBeVisible()
        await modal.locator('button[type="submit"]').click()
        await expect(modal).toContainText("Choose a savings action")
        await modal.getByRole("button", {name: "Close", exact: true}).click()
        await page.getByRole("button", {name: "+ Add purchase", exact: true}).first().click()
        await modal.locator('[name="form-0-activity_kind"]').selectOption("savings_purchase")
        await modal.locator("#add-form").click()
        await expect(modal.locator('[name="form-1-activity_kind"]')).toBeVisible()
        await modal.locator('[name="form-1-activity_kind"]').selectOption("contribution")
        await expect(modal.locator('[name="form-0-activity_kind"]')).toHaveValue("savings_purchase")
        await expect(modal.locator('[name="form-1-activity_kind"]')).toHaveValue("contribution")
    })
})
