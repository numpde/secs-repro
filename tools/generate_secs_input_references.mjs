// SPDX-License-Identifier: AGPL-3.0-only
// Refresh specimens and SECS-normalized reference vectors in the pinned image.
import { readFile, writeFile } from 'node:fs/promises';
import { createHash } from 'node:crypto';
import { readSpectrum } from '/opt/frontend/src/spectrum/readSpectrum.ts';
import { normalizeSpectrum } from '/opt/frontend/src/spectrum/normalize.ts';
import { NMRiumCore } from '/opt/frontend/node_modules/@zakodium/nmrium-core/dist/nmrium-core.js';
import * as plugins from '/opt/frontend/node_modules/@zakodium/nmrium-core-plugins/dist/nmrium-core-plugins.js';
import { generateInputFixtures } from './generate_input_fixtures.mjs';

const hash = (bytes) => createHash('sha256').update(bytes).digest('hex');
const referenceLockBytes = await readFile('/opt/reference/frontend_reference.json');
const referenceLock = JSON.parse(referenceLockBytes);
const referenceLockId = process.env.SECS_FRONTEND_REFERENCE_LOCK_ID;
if (!referenceLockId?.match(/^sha256:[0-9a-f]{64}$/)) {
  throw Error('The frontend reference image does not identify its reference lock');
}
const referenceBuildId = process.env.SECS_INPUT_REFERENCE_BUILD_ID;
if (!referenceBuildId?.match(/^sha256:[0-9a-f]{64}$/)) {
  throw Error('The frontend reference image does not identify the input reference producer');
}
const exporter = JSON.parse(await readFile('/opt/frontend/node_modules/convert-to-jcamp/package.json'));
if (exporter.version !== '7.0.1') throw Error('Fixture exporter must be convert-to-jcamp 7.0.1');
const files = [];
async function save(name, bytes, description, source = null, parent = null, members = null) {
  await writeFile(`/output/${name}`, bytes);
  files.push({ path: name, sha256: hash(bytes), description, ...(parent ? { parent } : {}), ...(members ? { members } : {}),
    origin: source ?? { generator: 'tools/generate_input_fixtures.mjs',
      author: 'secs-repro contributors', licence: 'AGPL-3.0-only',
      licence_text: 'LICENSE', basis: 'New synthetic test data; no experimental measurements copied' } });
}

await generateInputFixtures({ save, referenceSource: referenceLock });

const core = new NMRiumCore();
core.registerPlugins(plugins.recommended(core, [plugins.spectrum1DProcessings(),
  plugins.filtersToProcessingsMigrator(), plugins.autoProcessingsPipeline()]));
const previousFetch = globalThis.fetch;
try {
  globalThis.fetch = async () => { throw Error('Reference generation attempted a network fetch'); };
  for (const [name, entrypoint] of [
    ['stored-shift.nmrium', 'readNMRiumObject'],
    ['resource-embedded.nmrium.zip', 'readNMRiumArchive'],
  ]) {
    const record = files.find((item) => item.path === name);
    const bytes = await readFile(`/output/${name}`);
    const data = entrypoint === 'readNMRiumObject' ? JSON.parse(bytes) : bytes;
    const loaded = await core[entrypoint](data, { onLoadProcessing: { autoProcessing: false } });
    const [spectrum] = loaded.state.data.spectra;
    const normalized = normalizeSpectrum({ x: spectrum.data.x, y: spectrum.data.re });
    const reference = { reference_lock: referenceLockId, reference_build: referenceBuildId,
      input_sha256: hash(bytes), nucleus: spectrum.info.nucleus, dimension: spectrum.info.dimension,
      points: spectrum.data.re.length, first_ppm: spectrum.data.x[0], last_ppm: spectrum.data.x.at(-1),
      entrypoint, auto_processing: false, normalization: 'normalizeSpectrum', float32_cast: false,
      stored_processings: spectrum.processings, intensities: Array.from(normalized.spectrum.y) };
    const json = JSON.stringify(reference, (_, item) => ArrayBuffer.isView(item) ? Array.from(item) : item, 2) + '\n';
    await save(`${name}.reference.json`, json, `Pinned ${entrypoint} then normalization of stored processing`,
      { ...record.origin, generator: 'tools/generate_secs_input_references.mjs', basis: `Reference decoding and normalization of ${name}` }, name);
  }
} finally {
  globalThis.fetch = previousFetch;
}

for (const record of [...files].filter((item) => item.path.endsWith('.jdx')
  && !['peaks.jdx', 'carbon.jdx', 'synthetic-2d.jdx'].includes(item.path))) {
  const bytes = await readFile(`/output/${record.path}`);
  const loaded = await readSpectrum([new File([bytes], record.path)]);
  if (!loaded) throw Error(`Cannot generate a reference for ${record.path}: the loader returned no spectrum`);
  if (loaded.isFid) throw Error(`Cannot generate a reference for ${record.path}: processing left the data in the time domain`);
  if (loaded.meta.nucleus !== '1H') throw Error(`Cannot generate a proton reference for ${record.path}: the loader reported nucleus ${JSON.stringify(loaded.meta.nucleus)}`);
  if (record.path === 'fid-magnitude.jdx' && (!loaded.fromFid || !loaded.magnitude)) {
    throw Error(`Cannot admit the magnitude FID fixture: expected conversion from FID with magnitude output; observed fromFid=${loaded.fromFid}, magnitude=${loaded.magnitude}`);
  }
  const normalized = normalizeSpectrum(loaded.data);
  const reference = { reference_lock: referenceLockId, reference_build: referenceBuildId,
    input_sha256: record.sha256,
    nucleus: loaded.meta.nucleus, dimension: loaded.dimension, points: loaded.data.y.length,
    from_fid: loaded.fromFid, magnitude: loaded.magnitude,
    first_ppm: loaded.data.x[0], last_ppm: loaded.data.x.at(-1),
    entrypoint: 'readSpectrum', auto_processing: true, normalization: 'normalizeSpectrum', float32_cast: false,
    intensities: Array.from(normalized.spectrum.y) };
  await save(`${record.path}.reference.json`, JSON.stringify(reference) + '\n',
    `Pinned reference normalization of ${record.path}`,
    { ...record.origin, generator: 'tools/generate_secs_input_references.mjs', basis: `Derived by pinned reference normalization of ${record.path}` }, record.path);
}
await writeFile('/output/provenance.json', JSON.stringify({ reference_lock: referenceLockId,
  reference_build: referenceBuildId,
  generator_sources: {
    'tools/generate_input_fixtures.mjs': hash(await readFile(new URL('./generate_input_fixtures.mjs', import.meta.url))),
    'tools/generate_nmrium_fixtures.mjs': hash(await readFile(new URL('./generate_nmrium_fixtures.mjs', import.meta.url))),
    'tools/generate_secs_input_references.mjs': hash(await readFile(new URL(import.meta.url))),
  }, exporter: `${exporter.name}@${exporter.version} (${exporter.license})`, files }, null, 2) + '\n');
