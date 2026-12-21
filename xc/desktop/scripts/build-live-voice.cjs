const fs = require('node:fs')
const { rolldown } = require('rolldown')
async function build() {
  const banner = ['pitchy/LICENSE', 'fft.js/README.md'].map(name =>
    '/*! ' + fs.readFileSync('node_modules/' + name, 'utf8').split('#### LICENSE').pop() + ' */'
  ).join('\n')
  const bundle = await rolldown({ input: 'resources/little-c/voice.mjs' })
  await bundle.write({ file: 'dist/live-voice.mjs', format: 'es', banner, minify: true })
  await bundle.close()
}
build().catch(error => { console.error(error); process.exitCode = 1 })
