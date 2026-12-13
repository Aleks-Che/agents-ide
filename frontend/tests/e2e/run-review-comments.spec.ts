import { execFileSync } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import path from 'node:path'
import { api, expect, pair, test, workspace } from './support'

test('a saved diff comment is explicitly submitted to the selected agent stage', async ({
  page,
}) => {
  await pair(page)
  const root = workspace()
  mkdirSync(path.join(root, 'src'))
  const file = path.join(root, 'src/result.txt')
  writeFileSync(file, 'original\n')
  const git = (...args: string[]) =>
    execFileSync('git', ['-C', root, ...args], { windowsHide: true })
  git('add', 'src/result.txt')
  git(
    '-c',
    'user.name=Test',
    '-c',
    'user.email=test@example.invalid',
    'commit',
    '-qm',
    'baseline',
  )
  const project = await api(page, 'POST', '/projects', {
    name: `Diff review ${randomUUID()}`,
    workspace_path: root,
  })
  const chat = await api(page, 'POST', `/projects/${project.id}/chats`, {
    title: 'Review',
  })
  const profile = await api(page, 'POST', '/harness_profiles', {
    name: randomUUID(),
    harness_kind: 'codex',
    settings: { permission_mode: 'read_only' },
  })
  const template = await api(page, 'POST', '/templates', { name: randomUUID() })
  const version = await api(
    page,
    'POST',
    `/templates/${template.id}/versions`,
    {
      graph: {
        nodes: [
          { id: 'start', type: 'Start' },
          {
            id: 'first',
            type: 'AgentTask',
            label: 'Исправление',
            config: {
              prompt: 'Apply the review',
              harness_profile_id: profile.id,
              model: 'test',
            },
          },
          {
            id: 'commit',
            type: 'GitCommit',
            config: { allowlist: ['src/**'], generate_message: false },
          },
          { id: 'end', type: 'End' },
        ],
        edges: [
          { from: 'start', to: 'first' },
          { from: 'first', to: 'commit' },
          { from: 'commit', to: 'end' },
        ],
      },
    },
  )
  const binding = await api(page, 'POST', `/versions/${version.id}/bindings`, {
    project_id: project.id,
    name: 'review',
  })
  const run = await api(page, 'POST', '/runs', {
    project_id: project.id,
    chat_id: chat.id,
    binding_id: binding.id,
    execution_mode: 'real',
    message: 'Review local edits',
    idempotency_key: randomUUID(),
  })
  for (const stage of ['first', 'paused']) {
    execFileSync(
      path.resolve(
        '../backend/.venv',
        process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python',
      ),
      [
        path.resolve('tests/e2e/seed_chat_progress.py'),
        process.env.AGENTS_IDE_E2E_DATA_DIR!,
        run.id,
        stage,
      ],
      { windowsHide: true },
    )
  }
  writeFileSync(file, 'work in progress\n')
  async function openReview() {
    await page.reload()
    await page.getByRole('option', { name: new RegExp(project.name) }).click()
    await page.getByRole('button', { name: 'Запуски', exact: true }).click()
    await page.getByRole('button', { name: 'Открыть', exact: true }).click()
    await page
      .getByRole('button', { name: 'Ревью изменений', exact: true })
      .click()
  }
  await openReview()
  const note = 'Верни прежнее значение при пустом вводе.'
  await page
    .getByLabel('Изменённый файл')
    .selectOption({ label: 'src/result.txt' })
  await page.getByLabel('Место замечания').selectOption('new:1')
  await page.getByLabel('Замечание', { exact: true }).fill(note)
  await page.getByRole('button', { name: 'Сохранить замечание' }).click()
  const saved = page.getByRole('listitem').filter({ hasText: note })
  await expect(saved).toContainText('src/result.txt')
  await openReview()
  await expect(saved).toContainText('строка 1 после изменения')
  expect(await api(page, 'GET', `/runs/${run.id}/commands`)).toHaveLength(0)
  await page
    .getByLabel('Этап для исправления')
    .selectOption({ label: 'Исправление' })
  const submission = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST' &&
      response.url().endsWith(`/api/runs/${run.id}/commands`),
  )
  await page
    .getByRole('button', { name: 'Передать замечания и перезапустить этап' })
    .click()
  const response = await submission
  expect(response.ok()).toBeTruthy()
  expect(response.request().postDataJSON()).toMatchObject({
    command_type: 'restart_stage',
    payload: { node_id: 'first', review_revision: 1 },
  })
  const journal = await api(page, 'GET', `/runs/${run.id}/commands`)
  expect(journal).toHaveLength(1)
  expect(journal[0]).toMatchObject({ status: 'applied' })
})
