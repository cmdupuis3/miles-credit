import { describe, expect, it } from 'vitest';
import { parseInput } from './configforms';
import {
  applyOps, deleteAt, diffOps, getAt, isGen1, parsePath, pathString, sections, sectionText, setAt, spliceSection,
  touchedSections,
} from './yamlops';
import { parseConfig } from './yamlparse';

const TEXT = `# CREDIT gen2
save_loc: /glade/x  # outputs
data: &src
  source:
    ERA5:
      levels: [10, 50, 100]
trainer:
  type: era5-gen2
  epochs: &epochs 100   # total
  num_epoch: 10
  scheduler:
    scheduler_type: linear-warmup-cosine
    total: *epochs

validation_data: *src
pbs:
  walltime: 12:00:00
`;

describe('edit ops', () => {
  const base = parseConfig(TEXT);

  it('produce nothing for an unchanged config', () => {
    expect(diffOps(base, parseConfig(TEXT))).toEqual([]);
  });

  it('set only the keys that changed', () => {
    const draft = setAt(setAt(base, ['trainer', 'num_epoch'], 6), ['pbs', 'walltime'], '06:00:00');
    expect(diffOps(base, draft)).toEqual([
      { op: 'set', path: 'trainer.num_epoch', value: 6 },
      { op: 'set', path: 'pbs.walltime', value: '06:00:00' },
    ]);
  });

  it('change lists element by element while they keep or grow their length', () => {
    const grown = setAt(base, ['data', 'source', 'ERA5', 'levels'], [10, 70, 100, 200]);
    expect(diffOps(base, grown)).toEqual([
      { op: 'set', path: 'data.source.ERA5.levels.1', value: 70 },
      { op: 'set', path: 'data.source.ERA5.levels.3', value: 200 },
    ]);
    const shrunk = setAt(base, ['data', 'source', 'ERA5', 'levels'], [10]);
    expect(diffOps(base, shrunk)).toEqual([{ op: 'set', path: 'data.source.ERA5.levels', value: [10] }]);
  });

  it('delete removed keys and add new ones', () => {
    const draft = setAt(deleteAt(base, ['trainer', 'scheduler']), ['trainer', 'amp'], true);
    expect(diffOps(base, draft)).toEqual([
      { op: 'delete', path: 'trainer.scheduler', value: null },
      { op: 'set', path: 'trainer.amp', value: true },
    ]);
  });

  it('leave aliases to the studio: editing an anchor is one op', () => {
    const draft = setAt(base, ['trainer', 'epochs'], 60);
    expect(getAt(draft, ['trainer', 'scheduler', 'total'])).toBe(100); // the browser doesn't follow aliases...
    expect(diffOps(base, draft)).toEqual([{ op: 'set', path: 'trainer.epochs', value: 60 }]); // ...configedit does
  });

  it('escape keys the way configedit reads them, and read them back', () => {
    expect(pathString(['a', 'x.y', 'b[0]', 2])).toBe('a.x\\.y.b\\[0].2');
    expect(parsePath('a.x\\.y.b\\[0].2')).toEqual(['a', 'x.y', 'b[0]', 2]);
  });

  it('set mappings with numeric keys whole (configedit would read them as indices)', () => {
    const b = { levels: { '500': 'z', '850': 't' } };
    expect(diffOps(b, { levels: { '500': 'z', '850': 'q' } })).toEqual([
      { op: 'set', path: 'levels', value: { '500': 'z', '850': 'q' } }]);
  });

  it('re-apply onto a file that changed on HPC', () => {
    const draft = setAt(deleteAt(base, ['pbs']), ['trainer', 'num_epoch'], 5);
    const ops = diffOps(base, draft);
    const theirs = setAt(base, ['seed'], 7);
    const mine = applyOps(theirs, ops);
    expect(getAt(mine, ['trainer', 'num_epoch'])).toBe(5);
    expect(getAt(mine, ['pbs'])).toBeUndefined();
    expect(getAt(mine, ['seed'])).toBe(7);
    expect(touchedSections(ops)).toEqual(new Set(['pbs', 'trainer']));
  });
});

describe('sections', () => {
  it('find top-level keys and their lines, without trailing blanks', () => {
    const s = sections(TEXT);
    expect(s.map((x) => x.key)).toEqual(['save_loc', 'data', 'trainer', 'validation_data', 'pbs']);
    expect(sectionText(TEXT, s[2]!)).toBe(TEXT.split('\n').slice(6, 13).join('\n'));
  });

  it('splice an edited section back so aliases still resolve', () => {
    const s = sections(TEXT).find((x) => x.key === 'data')!;
    const edited = spliceSection(TEXT, s, 'data: &src\n  source:\n    ERA5:\n      levels: [10, 50]\n');
    const v = parseConfig(edited);
    expect(getAt(v, ['data', 'source', 'ERA5', 'levels'])).toEqual([10, 50]);
    expect(getAt(v, ['validation_data', 'source', 'ERA5', 'levels'])).toEqual([10, 50]);
    expect(getAt(v, ['trainer', 'num_epoch'])).toBe(10);
  });
});

describe('forms', () => {
  it('parse inputs by kind', () => {
    expect(parseInput('int', ' 12 ')).toEqual({ value: 12 });
    expect(parseInput('int', '1.5')).toEqual({ error: 'A whole number' });
    expect(parseInput('float', '1e-4')).toEqual({ value: 0.0001 });
    expect('error' in parseInput('float', 'fast')).toBe(true);
    expect(parseInput('text', '12:00:00')).toEqual({ value: '12:00:00' });
  });

  it('tell gen1 configs apart', () => {
    expect(isGen1(parseConfig(TEXT))).toBe(false);
    expect(isGen1({ trainer: { type: 'era5' }, data: { source: {} } })).toBe(true);
    expect(isGen1({ data: { variables: ['U'], save_loc: '/x' } })).toBe(true);
  });
});
