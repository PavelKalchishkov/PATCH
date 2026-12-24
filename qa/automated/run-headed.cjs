process.env.HEADED = '1';
require('node:child_process').spawnSync(process.execPath, ['--test','--test-concurrency=1','tests/staging.test.cjs'], {stdio:'inherit',env:process.env}).status === 0 || (process.exitCode=1);
