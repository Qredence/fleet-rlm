import { readFile } from 'node:fs/promises'
import { expect, test, type APIRequestContext, type Locator, type Page } from '@playwright/test'

// Needs a live stack with FLEET_PROJECTS_ENABLED=1 and object storage. No model calls are made.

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

/** Upload through "Add to project" and return the review dialog, not yet saved. */
async function reviewUpload(page: Page, name: string, text: string, as?: string): Promise<Locator> {
  await page.getByLabel('Add files to the project').setInputFiles({
    name, mimeType: 'text/csv', buffer: Buffer.from(text),
  })
  const dialog = page.getByRole('dialog', { name: 'Save to project' })
  await expect(dialog).toBeVisible()
  if (as) await dialog.getByRole('textbox', { name: 'Name' }).fill(as)
  return dialog
}

async function projectFiles(page: Page): Promise<Locator> {
  const list = page.getByRole('list', { name: 'Saved project files' })
  const toggle = page.getByRole('button', { name: 'Toggle Files panel' })
  await expect(toggle).toBeVisible()
  if ((await toggle.getAttribute('aria-expanded')) !== 'true') await toggle.click()
  await page.getByRole('tab', { name: 'Project' }).click()
  await expect(list).toBeVisible()
  return list
}

test('two tabs race to one project path without losing the rejected draft', async ({ browser, request }) => {
  const project = await created(request, '/api/projects', { name: `Race ${Date.now()}` })
  const a = await created(request, '/api/sessions', { project_id: project.id, title: 'Tab A' })
  const b = await created(request, '/api/sessions', { project_id: project.id, title: 'Tab B' })
  const context = await browser.newContext({ acceptDownloads: true })
  const first = await context.newPage()
  const second = await context.newPage()
  await openSession(first, a)
  await openSession(second, b)

  // Both review a new sources/data.csv from the same, empty base.
  const winner = await reviewUpload(first, 'data.csv', 'row,value\nA,10\nB,20\n')
  const loser = await reviewUpload(second, 'data.csv', 'row,value\nA,10\nB,25\n')
  await winner.getByRole('button', { name: 'Save to project' }).click()
  await expect(winner).toBeHidden()
  await loser.getByRole('button', { name: 'Save to project' }).click()

  const rejected = loser.getByRole('alert')
  await expect(rejected).toContainText('Not saved. Your draft is unchanged.')
  await expect(rejected).toContainText('Another session saved revision 1 of sources/data.csv')
  await expect(rejected).toBeFocused()
  await expect(loser.getByRole('button', { name: 'Review replacement' })).toBeVisible()
  const download = second.waitForEvent('download')
  await loser.getByRole('button', { name: 'Download draft' }).click()
  expect(await readFile(await (await download).path(), 'utf8')).toBe('row,value\nA,10\nB,25\n')

  // Reload: the losing upload stays in its session and the tab sees the winner's revision.
  const uploads = await (await request.get(`/api/sessions/${b.id}/files`)).json()
  expect(uploads.map((file: { path: string }) => file.path)).toContain('files/data.csv')
  await second.reload()
  const files = await projectFiles(second)
  await expect(files).toContainText('sources/data.csv')
  await expect(files).toContainText('Revision 1')

  // Distinct targets from the same base both succeed.
  const left = await reviewUpload(first, 'left.csv', 'row,value\nL,1\n')
  const right = await reviewUpload(second, 'right.csv', 'row,value\nR,2\n')
  await left.getByRole('button', { name: 'Save to project' }).click()
  await right.getByRole('button', { name: 'Save to project' }).click()
  await expect(left).toBeHidden()
  await expect(right).toBeHidden()
  await second.getByRole('button', { name: 'Refresh project files' }).click()
  await expect(files).toContainText('sources/left.csv')
  await expect(files).toContainText('sources/right.csv')

  // Deleting the session that published a version keeps the project copy readable.
  expect((await request.delete(`/api/sessions/${a.id}`)).status()).toBe(204)
  await second.reload()
  const after = await projectFiles(second)
  await after.getByRole('button', { name: 'Preview sources/data.csv' }).click()
  await expect(second.getByText('Saved project file · revision 1')).toBeVisible()
  await expect(second.getByText('B,20')).toBeVisible()
  await context.close()
})
