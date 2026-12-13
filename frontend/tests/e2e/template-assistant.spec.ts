import { randomUUID } from 'node:crypto'
import type { Page, Route } from '@playwright/test'
import { test, expect, pair, api } from './support'

const model = {
  connection_id: 'test-connection',
  connection_name: 'Помощник',
  model_id: 'writer',
}
const draft = {
  schema_version: '1.0.0',
  origin: 'local',
  required_features: [],
  inputs: {},
  settings: {},
  graph: {
    nodes: [
      { id: 'start', type: 'Start', label: 'Начало', position: { x: 0, y: 0 } },
      { id: 'end', type: 'End', label: 'Готово', position: { x: 300, y: 0 } },
    ],
    edges: [{ source: 'start', target: 'end' }],
  },
}

async function openEditor(page: Page, withModels = true) {
  await pair(page)
  await page.setViewportSize({ width: 1560, height: 1000 })
  await page.route('**/api/assistance/models', (route) =>
    route.fulfill({ json: withModels ? [model] : [] }),
  )
  await page.getByRole('button', { name: 'Шаблоны', exact: true }).click()
  await page.getByRole('button', { name: 'Новый шаблон', exact: true }).click()
  const name = `AI ${randomUUID()}`
  await page.getByLabel('Название шаблона', { exact: true }).fill(name)
  await page
    .getByRole('button', { name: 'Создать шаблон', exact: true })
    .click()
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  await page
    .getByRole('button', { name: 'ИИ-генератор шаблонов', exact: true })
    .click()
  const chat = page.getByRole('dialog', {
    name: 'ИИ-генератор шаблонов',
    exact: true,
  })
  await expect(chat).toBeVisible()
  return { name, chat }
}

test('creates, refines, undoes and saves a template through the editor chat', async ({
  page,
}) => {
  const requests: Array<Record<string, unknown>> = []
  const revised = structuredClone(draft)
  revised.graph.nodes[1].label = 'Завершено'
  await page.route('**/api/assistance/templates/*/messages', async (route) => {
    requests.push(route.request().postDataJSON())
    await route.fulfill({
      json: {
        content:
          requests.length === 1
            ? 'Создан простой процесс.'
            : 'Изменено название последнего этапа.',
        document: requests.length === 1 ? draft : revised,
      },
    })
  })
  const { name, chat } = await openEditor(page)
  await chat.getByLabel('Задача для генератора').fill('Создай простой процесс')
  await chat.getByRole('button', { name: 'Отправить', exact: true }).click()
  await expect(chat.getByRole('log')).toContainText('Создан простой процесс.')
  await expect(page.locator('.graph-node-list').first()).toContainText('Готово')
  const template = (await api(page, 'GET', '/templates')).find(
    (item: { name: string }) => item.name === name,
  )
  expect(template.draft.graph).toEqual({})
  // Escape closes only the assistant; the editor remains open and retains the conversation.
  await chat.getByLabel('Задача для генератора').press('Escape')
  await expect(chat).toHaveCount(0)
  await expect(page.getByRole('heading', { name, exact: true })).toBeVisible()
  await page
    .getByRole('button', { name: 'ИИ-генератор шаблонов', exact: true })
    .click()
  await expect(chat.getByRole('log')).toContainText('Создан простой процесс.')
  await chat
    .getByLabel('Задача для генератора')
    .fill('Переименуй последний этап в Завершено')
  await chat.getByLabel('Задача для генератора').press('Enter')
  await expect(chat.getByRole('log')).toContainText(
    'Изменено название последнего этапа.',
  )
  expect(requests[1].document).toEqual(draft)
  expect(requests[1].history).toEqual([
    { role: 'user', content: 'Создай простой процесс' },
    { role: 'assistant', content: 'Создан простой процесс.' },
  ])
  await expect(page.locator('.graph-node-list').first()).toContainText(
    'Завершено',
  )
  await chat.getByRole('button', { name: 'Отменить изменение ИИ' }).click()
  await expect(page.locator('.graph-node-list').first()).toContainText('Готово')
  await chat.getByRole('button', { name: 'Свернуть генератор' }).click()
  await page.getByRole('button', { name: 'Сохранить', exact: true }).click()
  await expect(
    page.getByText('Шаблон сохранён. Существующие привязки обновлены.'),
  ).toBeVisible()
  expect(
    (await api(page, 'GET', `/templates/${template.id}`)).draft.graph,
  ).toEqual(draft.graph)
})

test('preserves manual edits made during generation and supports retry', async ({
  page,
}) => {
  let held: Route | undefined
  await page.route('**/api/assistance/templates/*/messages', (route) => {
    held = route
  })
  const { chat } = await openEditor(page)
  await chat.getByLabel('Задача для генератора').fill('Создай процесс')
  await chat.getByRole('button', { name: 'Отправить', exact: true }).click()
  await expect(chat.getByRole('status')).toBeVisible()
  await page.getByRole('button', { name: '+ Start', exact: true }).click()
  await expect.poll(() => !!held).toBe(true)
  await held!.fulfill({ json: { content: 'Готово', document: draft } })
  await expect(chat.getByRole('alert')).toContainText('Схема изменилась')
  await expect(
    page.locator('.graph-node-list').first().getByRole('button'),
  ).toHaveCount(1)
  await expect(chat.getByLabel('Задача для генератора')).toHaveValue(
    'Создай процесс',
  )
  await expect(chat.getByRole('log')).not.toContainText('Готово')
  await chat.getByRole('button', { name: 'Отправить', exact: true }).click()
  await expect(chat.getByRole('status')).toBeVisible()
  await chat.getByRole('button', { name: 'Остановить ожидание' }).click()
  await expect(
    chat.getByRole('button', { name: 'Отправить', exact: true }),
  ).toBeEnabled()
})

test('answers questions without changing the graph and handles provider errors', async ({
  page,
}) => {
  let count = 0
  await page.route('**/api/assistance/templates/*/messages', (route) => {
    count++
    return count === 1
      ? route.fulfill({
          json: { content: 'Какой результат нужен?', document: null },
        })
      : route.fulfill({
          status: 502,
          json: {
            code: 'template_assistant_provider_failed',
            message: 'Модель недоступна',
            details: {},
          },
        })
  })
  const { chat } = await openEditor(page)
  await chat.getByLabel('Задача для генератора').fill('Помоги с шаблоном')
  await chat.getByLabel('Задача для генератора').press('Enter')
  await expect(chat.getByRole('log')).toContainText('Какой результат нужен?')
  await expect(
    page.locator('.graph-node-list').first().getByRole('button'),
  ).toHaveCount(0)
  await chat.getByLabel('Задача для генератора').fill('Нужен текст')
  await chat.getByLabel('Задача для генератора').press('Enter')
  await expect(chat.getByRole('alert')).toContainText('Модель недоступна')
  await expect(chat.getByLabel('Задача для генератора')).toHaveValue(
    'Нужен текст',
  )
})

test('explains how to enable the generator when no model is configured', async ({
  page,
}) => {
  const { chat } = await openEditor(page, false)
  await expect(chat).toContainText('Добавьте подключение и модель')
  await chat.getByLabel('Задача для генератора').fill('Создай процесс')
  await expect(
    chat.getByRole('button', { name: 'Отправить', exact: true }),
  ).toBeDisabled()
})
