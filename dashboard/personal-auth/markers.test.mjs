import assert from 'node:assert/strict'
import test from 'node:test'
import { markers, checkMarkers } from './markers.mjs'

const { A, B, C, D } = markers

test('helper accepts each isolated observation and the owner control', () => {
  checkMarkers({brief:A}, ['A'])
  checkMarkers(B, ['B'])
  checkMarkers([{brief:A},{brief:B},{brief:C}], ['A','B','C'])
  checkMarkers({state:'unavailable'}, [])
})

test('helper rejects sibling data in either direction, including nested metadata', () => {
  assert.throws(() => checkMarkers({brief:A, more:[{title:B}]}, ['A']), /Unexpected assignment marker B/)
  assert.throws(() => checkMarkers({brief:B, links:{[A]:true}}, ['B']), /Unexpected assignment marker A/)
})

test('helper rejects another home, residual content and missing expected data', () => {
  assert.throws(() => checkMarkers([A,B,C,D], ['A','B','C']), /Unexpected assignment marker D/)
  assert.throws(() => checkMarkers({stale:A}, []), /Unexpected assignment marker A/)
  assert.throws(() => checkMarkers({}, ['B']), /Missing assignment marker B/)
  assert.throws(() => checkMarkers(undefined, []), /Invalid test input/)
})

test('failure text omits the observed content', () => {
  assert.throws(() => checkMarkers({value:'private-example',brief:C}, []),
    error => error.message === 'Unexpected assignment marker C')
})
