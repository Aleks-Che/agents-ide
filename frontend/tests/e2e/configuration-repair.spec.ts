import { execFileSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import type { Page } from '@playwright/test'
import path from 'node:path'
import { test, expect, pair, api, workspace } from './support'

async function stoppedStage(page: Page, native = false) {
  await pair(page)
  const project = await api(page, 'POST', '/projects', {
    name: `Repair ${randomUUID()}`,
    workspace_path: workspace(),
  })
  const chat = await api(page, 'POST', `/projects/${project.id}/chats`, {
    title: 'Фронтэнд',
  })
  const profile = await api(page, 'POST', '/harness_profiles', {
    name: `Agent ${randomUUID()}`,
    harness_kind: 'codex',
    settings: { permission_mode: 'read_only' },
  })
  const template = await api(page, 'POST', '/templates', {
    name: `Repair ${randomUUID()}`,
  })
  const version = await api(
    page,
    'POST',
    `/templates/${template.id}/versions`,
    {
      graph: {
        nodes: [
          { id: 's', type: 'Start' },
          {
            id: 'agenttask_3',
            type: 'AgentTask',
            config: {
              prompt: 'Build frontend',
              model_selection: {
                kind: 'direct',
                harness_profile_id: profile.id,
                model_id: 'old-model',
              },
            },
          },
          { id: 'e', type: 'End' },
        ],
        edges: [
          { from: 's', to: 'agenttask_3' },
          { from: 'agenttask_3', to: 'e' },
        ],
      },
    },
  )
  const binding = await api(page, 'POST', `/versions/${version.id}/bindings`, {
    project_id: project.id,
    name: 'main',
  })
  const run = await api(page, 'POST', '/runs', {
    project_id: project.id,
    chat_id: chat.id,
    binding_id: binding.id,
    execution_mode: 'simulated',
    message: 'Build',
    idempotency_key: randomUUID(),
  })
  execFileSync(
    path.resolve(
      '../backend/.venv',
      process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python',
    ),
    [
      path.resolve('tests/e2e/seed_configuration_repair.py'),
      process.env.AGENTS_IDE_E2E_DATA_DIR!,
      run.id,
      ...(native ? ['--native'] : []),
    ],
    { windowsHide: true },
  )
  await page.reload()
  await page.getByRole('option', { name: new RegExp(project.name) }).click()
  await page.getByRole('option', { name: /Фронтэнд/ }).click()
  await page.getByRole('button', { name: 'Исправить через ИИ-чат' }).click()
  return { project, chat, profile, run, version }
}

test('assistant edits, validates and retries a configuration failure without restarting the run', async ({
  page,
}) => {
  const { profile, run, version } = await stoppedStage(page)
  const assistant = page.getByRole('dialog', { name: 'ИИ-помощник' })
  await assistant
    .getByRole('button', { name: 'Исправить конфигурацию', exact: true })
    .click()
  const tool = assistant.getByRole('region', {
    name: /Исправление конфигурации/,
  })
  const confirm = tool.getByRole('button', {
    name: 'Сохранить настройки и повторить этап',
  })
  await expect(confirm).toBeDisabled()
  await tool.getByLabel('ID модели', { exact: true }).fill('fixed-model')
  await tool.getByText('Все настройки этапа (JSON)', { exact: true }).click()
  const config = tool.getByRole('textbox', {
    name: 'Настройки этапа (JSON)',
    exact: true,
  })
  const valid = await config.inputValue()
  await config.fill('{ broken')
  await tool
    .getByRole('button', { name: 'Проверить настройки', exact: true })
    .click()
  await expect(tool.getByRole('alert')).toBeVisible()
  await expect(confirm).toBeDisabled()
  await config.fill(valid)
  await tool
    .getByRole('button', { name: 'Проверить настройки', exact: true })
    .click()
  await expect(confirm).toBeEnabled()
  await tool.getByLabel('ID модели', { exact: true }).fill('final-model')
  await expect(confirm).toBeDisabled()
  await tool
    .getByRole('button', { name: 'Проверить настройки', exact: true })
    .click()
  await expect(confirm).toBeEnabled()
  await api(page, 'PATCH', `/harness_profiles/${profile.id}`, {
    expected_version: profile.version,
    name: `${profile.name} changed`,
  })
  await confirm.click()
  await expect(tool.getByRole('alert')).toContainText('Повторите проверку')
  await tool
    .getByRole('button', { name: 'Проверить настройки', exact: true })
    .click()
  await expect(confirm).toBeEnabled()
  await page.screenshot({
    path: 'test-results/configuration-repair.png',
    fullPage: true,
  })
  await confirm.click()
  await expect(assistant.getByRole('log')).toContainText(
    'Этап поставлен в очередь на повтор',
  )
  const updated = await api(page, 'GET', `/runs/${run.id}`)
  expect(updated.state).toBe('queued')
  const original = await api(page, 'GET', `/versions/${version.id}`)
  expect(original.graph.nodes[1].config.model_selection.model_id).toBe(
    'old-model',
  )
})

test('automatic repair button sends a chat instruction and the server actually retries the stage', async ({
  page,
}) => {
  const { run, project } = await stoppedStage(page, true)
  const server = createServer((request, response) => {
    request.resume()
    request.on('end', () => {
      response.writeHead(200, { 'Content-Type': 'application/json' })
      response.end(
        JSON.stringify({
          choices: [
            {
              message: {
                content: JSON.stringify({
                  action: 'repair_harness_installation',
                  run_id: run.id,
                  content: 'Проверю установку.',
                }),
              },
            },
          ],
        }),
      )
    })
  })
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
  try {
    const connection = await api(page, 'POST', '/connections', {
      name: `Assistant ${randomUUID()}`,
      base_url: `http://127.0.0.1:${(server.address() as AddressInfo).port}/v1`,
      manual_models: ['repair-model'],
    })
    // Suggestion generation is independent of executing the requested repair.
    await page.route('**/api/assistance/suggestions', (route) =>
      route.fulfill({ json: { questions: [] } }),
    )
    await page.reload()
    await page.getByRole('option', { name: new RegExp(project.name) }).click()
    await page.getByRole('option', { name: /Фронтэнд/ }).click()
    await page.getByRole('button', { name: 'Исправить через ИИ-чат' }).click()
    const assistant = page.getByRole('dialog', { name: 'ИИ-помощник' })
    await assistant
      .getByRole('combobox', { name: 'Модель', exact: true })
      .selectOption(`${connection.id}:repair-model`)
    const responsePromise = page.waitForResponse('**/api/assistance/messages')
    await assistant
      .getByRole('button', { name: 'Исправить автоматически', exact: true })
      .click()
    const response = await responsePromise
    expect(response.status()).toBe(200)
    expect(response.request().postDataJSON().message).toContain(
      'самостоятельно',
    )
    expect(response.request().postDataJSON().connection_id).toBe(connection.id)
    const body = await response.json()
    expect(body.actions[0].tool).toBe('repair_harness_installation')
    await expect(assistant.getByRole('log')).toContainText(
      'Этап поставлен в очередь на повтор',
    )
    await expect(
      assistant.getByRole('button', {
        name: 'Исправить автоматически',
        exact: true,
      }),
    ).toHaveCount(0)
    expect((await api(page, 'GET', `/runs/${run.id}`)).state).toBe('queued')
    await expect(
      page.getByRole('button', { name: 'Исправить через ИИ-чат' }),
    ).toHaveCount(0)
    await page.screenshot({
      path: 'test-results/configuration-auto-repair.png',
      fullPage: true,
    })
  } finally {
    server.closeAllConnections()
    await new Promise<void>((resolve, reject) =>
      server.close((error) => (error ? reject(error) : resolve())),
    )
  }
})
