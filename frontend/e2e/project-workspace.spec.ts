import { readFile } from 'node:fs/promises'
import { expect, test, type APIRequestContext, type BrowserContext, type Locator, type Page } from '@playwright/test'

// Needs a live stack with object storage. No model calls are made.

interface Created { id: string }

async function created(request: APIRequestContext, url: string, data: object): Promise<Created> {
  const response = await request.post(url, { data })
  expect(response.status(), await response.text()).toBe(201)
  return response.json()
}

async function openSession(page: Page, session: Created) {
  await page.goto(`/#/sessions/${session.id}`)
  await expect(page.getByRole('textbox', { name: /message/i })).toBeVisible()
}

async function upload(page: Page, name: string, text: string) {
  await page.getByLabel('Attach workspace files').setInputFiles({
    name, mimeType: 'text/csv', buffer: Buffer.from(text),
  })
}

async function replacement(page: Page, text: string) {
  await upload(page, 'data.csv', text)
  const dialog = page.getByRole('dialog', { name: 'Save to project' })
  await expect(dialog).toContainText('Revision 1')
  return dialog
}

async function projectFiles(page: Page): Promise<Locator> {
  const list = page.getByRole('list', { name: 'Saved project files' })
  const toggle = page.getByRole('button', { name: 'Toggle Files panel' })
  await expect(toggle).toBeVisible()
  if ((await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click()
  await page.getByRole('tab', { name: 'Context' }).click()
  await page.getByRole('button', { name: 'sources', exact: true }).click()
  await expect(list).toBeVisible()
  return list
}

const token = process.env.FLEET_API_BEARER_TOKEN
test.use({ extraHTTPHeaders: token ? { Authorization: `Bearer ${token}` } : {} })

test('two tabs race to one project path without losing the rejected draft', async ({ browser, request, baseURL }) => {
  const context = await browser.newContext({ baseURL, extraHTTPHeaders: {} })
  const origin = new URL(baseURL!).origin
  if (token) {
    await context.addInitScript(({ origin, token }) => {
      const page = globalThis as typeof globalThis & { location: { origin: string } }
      if (page.location.origin === origin) sessionStorage.setItem('fleet-rlm.bearer-token', token)
    }, { origin, token })
  }
  const project = await created(request, '/api/projects', { name: `Race ${Date.now()}` })
  const sessions = new Set<string>()
  const thread = async (title: string) => {
    const session = await created(request, '/api/sessions', { project_id: project.id, title })
    sessions.add(session.id)
    return session
  }
  try {
    await race(context, request, await thread('Tab A'), await thread('Tab B'), sessions)
  } finally {
    for (const id of sessions) {
      const response = await request.delete(`/api/sessions/${id}`).catch(() => null)
      expect.soft(response?.status()).toBe(204)
    }
    await context.close()
    const url = `/api/projects/${project.id}`
    const current = await request.get(url)
    expect(current.ok()).toBeTruthy()
    const archive = await request.patch(url, { data: { expected_revision: (await current.json()).revision, archive: true } })
    expect(archive.ok()).toBeTruthy()
  }
})

async function race(context: BrowserContext, request: APIRequestContext, a: Created, b: Created, sessions: Set<string>) {
  const first = await context.newPage()
  const second = await context.newPage()
  await openSession(first, a)
  await openSession(second, b)

  await upload(first, 'data.csv', 'row,value\nA,10\nB,15\n')
  await expect(first.getByText(/Saved to project as sources\/data.csv/)).toBeVisible()
  await Promise.all([first.reload(), second.reload()])
  for (const page of [first, second]) await expect(await projectFiles(page)).toContainText('data.csv')
  const winner = await replacement(first, 'row,value\nA,10\nB,20\n')
  const loser = await replacement(second, 'row,value\nA,10\nB,25\n')
  await winner.getByRole('button', { name: 'Save new version' }).click()
  await expect(winner).toBeHidden()
  const rejectedSave = second.waitForResponse(r => r.url().endsWith('/files') && r.request().method() === 'POST')
  await loser.getByRole('button', { name: 'Save new version' }).click()
  expect((await rejectedSave).status()).toBe(412)

  const rejected = loser.getByRole('alert')
  await expect(rejected).toContainText('Not saved. Your draft is unchanged.')
  await expect(rejected).toContainText('Another session saved revision 2 of sources/data.csv')
  await expect(rejected).toBeFocused()
  await expect(loser.getByRole('button', { name: 'Review replacement' })).toBeVisible()
  const download = second.waitForEvent('download')
  await loser.getByRole('button', { name: 'Download draft' }).click()
  expect(await readFile(await (await download).path(), 'utf8')).toBe('row,value\nA,10\nB,25\n')

  await loser.getByRole('button', { name: 'Review replacement' }).press('Enter')
  await expect(loser).toContainText('Revision 2')
  await loser.getByRole('textbox', { name: 'Name' }).fill('alternative.csv')
  await loser.getByRole('button', { name: 'Save to project' }).click()
  await expect(loser).toBeHidden()

  // Reload: the losing upload stays in its session and the tab sees the winner's revision.
  const uploads = await (await request.get(`/api/sessions/${b.id}/files`)).json()
  expect(uploads.map((file: { path: string }) => file.path)).toContain('files/data.csv')
  await second.reload()
  const files = await projectFiles(second)
  await expect(files).toContainText('data.csv')
  await expect(files).toContainText('alternative.csv')
  await first.reload()
  await expect(await projectFiles(first)).toContainText('data.csv')
  await Promise.all([upload(first, 'left.csv', 'row,value\nL,1\n'), upload(second, 'right.csv', 'row,value\nR,2\n')])
  await expect(first.getByText(/Saved to project as sources\/left.csv/)).toBeVisible()
  await expect(second.getByText(/Saved to project as sources\/right.csv/)).toBeVisible()
  await second.getByRole('button', { name: 'Refresh project files' }).click()
  await expect(files).toContainText('left.csv')
  await expect(files).toContainText('right.csv')

  // Deleting the session that published a version keeps the project copy readable.
  expect((await request.delete(`/api/sessions/${a.id}`)).status()).toBe(204)
  sessions.delete(a.id)
  await second.reload()
  const after = await projectFiles(second)
  await after.getByRole('button', { name: 'Preview sources/data.csv' }).click()
  await expect(second.getByRole('heading', { name: /^Revision 2 · / })).toBeVisible()
  await expect(second.getByText('B,20')).toBeVisible()
  await second.setViewportSize({ width: 390, height: 844 })
  await second.reload()
  await expect(second.getByRole('textbox', { name: /message/i })).toBeVisible()
  await upload(second, 'data.csv', 'row,value\nA,10\nB,30\n')
  const review = second.getByRole('dialog', { name: 'Save to project' })
  await expect(review).toBeVisible()
  const width = await second.locator('html').evaluate((root: { scrollWidth: number }) => root.scrollWidth)
  expect(width).toBeLessThanOrEqual(390)
  await second.keyboard.press('Escape')
  await expect(review).toBeHidden()
}
