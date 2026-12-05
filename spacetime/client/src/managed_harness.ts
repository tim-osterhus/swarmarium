import { generateKeyPairSync } from 'node:crypto';
import { ChildProcess, spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import { fileURLToPath } from 'node:url';
import { SecretRedactor } from './redact.js';
import { StdbHttpAdminClient, rawHttpJsonRequest } from './http_client.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const DEFAULT_REPO_ROOT = path.resolve(__dirname, '..', '..', '..');

export function assertPathOutsideRepo(filePath: string, label: string, repoRoot = DEFAULT_REPO_ROOT): string {
  const resolvedRoot = path.resolve(repoRoot);
  const resolved = path.resolve(filePath);
  const rel = path.relative(resolvedRoot, resolved);
  if (!rel.startsWith('..') && !path.isAbsolute(rel)) {
    throw new Error(`${label} must be strictly outside source repository (${resolvedRoot}); got ${resolved}`);
  }
  return resolved;
}

export function resolveExecutablePath(bin: string): string {
  if (bin.includes('/') || bin.includes('\\') || bin.startsWith('.')) {
    return path.resolve(bin);
  }
  return bin;
}

export function defaultEngineBin(repoRoot = DEFAULT_REPO_ROOT): string {
  return (
    process.env.SWARMARIUM_STDB_ENGINE_BIN ||
    path.resolve(
      repoRoot,
      '..',
      'spacetime-runtime',
      'engine-2.17.0',
      process.platform === 'win32' ? 'spacetimedb-standalone.exe' : 'spacetimedb-standalone',
    )
  );
}

export function defaultCliBin(repoRoot = DEFAULT_REPO_ROOT): string {
  return (
    process.env.SWARMARIUM_STDB_CLI_BIN ||
    path.resolve(
      repoRoot,
      '..',
      'spacetime-runtime',
      'engine-2.17.0',
      process.platform === 'win32' ? 'spacetimedb-cli.exe' : 'spacetimedb-cli',
    )
  );
}

export function defaultRunDir(subName: string, repoRoot = DEFAULT_REPO_ROOT): string {
  return path.resolve(repoRoot, '..', 'spacetime-runtime', 'run-client', subName);
}

export function defaultPythonBin(): string {
  return process.env.SWARMARIUM_PYTHON || (process.platform === 'win32' ? 'python' : 'python3');
}

export interface ManagedStdbConfig {
  engineBin: string;
  cliBin: string;
  modulePath: string;
  runDir: string;
  port: number;
  dbName: string;
  redactor: SecretRedactor;
}

export interface ManagedGatewayConfig {
  repoRoot: string;
  pythonBin: string;
  dsn: string;
  port: number;
  ownerToken?: string;
  seedTestActors?: boolean;
  redactor: SecretRedactor;
  logPath: string;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export async function waitForProcessExit(child: ChildProcess, timeoutMs = 10_000): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) {
    return;
  }
  await new Promise<void>((resolve) => {
    const timer = setTimeout(() => {
      try {
        child.kill('SIGKILL');
      } catch {
        // Ignore if already exited.
      }
      resolve();
    }, timeoutMs);
    child.once('exit', () => {
      clearTimeout(timer);
      resolve();
    });
  });
}

export async function stopChildCleanly(child: ChildProcess | null): Promise<void> {
  if (!child || child.exitCode !== null || child.signalCode !== null) {
    return;
  }
  try {
    child.kill('SIGTERM');
  } catch {
    // Ignore kill errors if process already exited.
  }
  await waitForProcessExit(child, 8_000);
}

export class ManagedStdbServer {
  private readonly cfg: ManagedStdbConfig;
  private readonly runDir: string;
  private readonly engineBin: string;
  private readonly cliBin: string;
  private readonly modulePath: string;
  private readonly dataDir: string;
  private readonly cliRootDir: string;
  private readonly cliConfigPath: string;
  private readonly privKeyPath: string;
  private readonly pubKeyPath: string;
  private readonly engineLogPath: string;

  private proc: ChildProcess | null = null;
  private logStream: fs.WriteStream | null = null;
  private _ownerIdentity = '';
  private _ownerToken = '';

  constructor(cfg: ManagedStdbConfig) {
    this.cfg = cfg;
    this.runDir = assertPathOutsideRepo(path.resolve(cfg.runDir), 'runDir');
    this.engineBin = resolveExecutablePath(cfg.engineBin);
    this.cliBin = resolveExecutablePath(cfg.cliBin);
    this.modulePath = path.resolve(cfg.modulePath);
    fs.mkdirSync(this.runDir, { recursive: true });
    this.dataDir = path.join(this.runDir, 'data');
    this.cliRootDir = path.join(this.runDir, 'cli-root');
    this.cliConfigPath = path.join(this.runDir, 'cli.toml');
    this.privKeyPath = path.join(this.runDir, 'jwt-private.pem');
    this.pubKeyPath = path.join(this.runDir, 'jwt-public.pem');
    this.engineLogPath = path.join(this.runDir, 'spacetimedb-standalone.log');
  }

  get resolvedRunDir(): string {
    return this.runDir;
  }

  get stdbUrl(): string {
    return `http://127.0.0.1:${this.cfg.port}`;
  }

  get dbName(): string {
    return this.cfg.dbName;
  }

  get stdbDsn(): string {
    return `spacetimedb://127.0.0.1:${this.cfg.port}/${this.cfg.dbName}`;
  }

  get ownerIdentity(): string {
    return this._ownerIdentity;
  }

  get ownerToken(): string {
    return this._ownerToken;
  }

  get persistedDataDir(): string {
    return this.dataDir;
  }

  get standaloneLogPath(): string {
    return this.engineLogPath;
  }

  private ensureKeypair(): void {
    if (fs.existsSync(this.privKeyPath) && fs.existsSync(this.pubKeyPath)) {
      return;
    }
    const { privateKey, publicKey } = generateKeyPairSync('ec', {
      namedCurve: 'prime256v1',
      privateKeyEncoding: { type: 'pkcs8', format: 'pem' },
      publicKeyEncoding: { type: 'spki', format: 'pem' },
    });
    fs.writeFileSync(this.privKeyPath, privateKey, { encoding: 'utf8', mode: 0o600 });
    fs.writeFileSync(this.pubKeyPath, publicKey, { encoding: 'utf8', mode: 0o644 });
  }

  async startEngine(): Promise<void> {
    if (this.proc && this.proc.exitCode === null) {
      return;
    }
    this.ensureKeypair();
    fs.mkdirSync(this.dataDir, { recursive: true });
    fs.mkdirSync(this.cliRootDir, { recursive: true });

    this.logStream = fs.createWriteStream(this.engineLogPath, { flags: 'a' });
    this.proc = spawn(
      this.engineBin,
      [
        'start',
        '--listen-addr',
        `127.0.0.1:${this.cfg.port}`,
        '--data-dir',
        this.dataDir,
        '--non-interactive',
        '--jwt-priv-key-path',
        this.privKeyPath,
        '--jwt-pub-key-path',
        this.pubKeyPath,
      ],
      {
        cwd: this.runDir,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
      },
    );

    const logStream = this.logStream;
    this.proc.stdout?.on('data', (chunk: Buffer) => {
      logStream.write(this.cfg.redactor.redactText(chunk.toString('utf8')));
    });
    this.proc.stderr?.on('data', (chunk: Buffer) => {
      logStream.write(this.cfg.redactor.redactText(chunk.toString('utf8')));
    });

    const deadline = Date.now() + 20_000;
    while (Date.now() < deadline) {
      if (this.proc.exitCode !== null) {
        throw new Error(`spacetimedb-standalone exited early with code ${this.proc.exitCode}`);
      }
      try {
        const resp = await rawHttpJsonRequest({
          baseUrl: this.stdbUrl,
          method: 'GET',
          path: '/v1/ping',
          timeoutMs: 1_000,
          redactor: this.cfg.redactor,
        });
        if (resp.status === 200) {
          return;
        }
      } catch {
        // Still starting.
      }
      await sleep(100);
    }
    throw new Error(`Timed out waiting for spacetimedb-standalone on ${this.stdbUrl}/v1/ping`);
  }

  async bootstrapAndPublish(): Promise<{ publishStdoutRedacted: string }> {
    await this.startEngine();
    // Mint fresh disposable owner identity from the loopback standalone server.
    const mintResp = await rawHttpJsonRequest<{ identity: string; token: string }>({
      baseUrl: this.stdbUrl,
      method: 'POST',
      path: '/v1/identity',
      timeoutMs: 10_000,
      redactor: this.cfg.redactor,
    });
    if (mintResp.status !== 200 || !mintResp.body?.identity || !mintResp.body?.token) {
      throw new Error(`Failed to mint owner identity: status=${mintResp.status}`);
    }
    this._ownerIdentity = mintResp.body.identity;
    this._ownerToken = mintResp.body.token;
    this.cfg.redactor.register(this._ownerToken, 'owner_token');

    // Login ONLY into isolated per-run CLI config (never global config or Maincloud).
    const loginRes = spawnSync(
      this.cliBin,
      [
        '--root-dir',
        this.cliRootDir,
        '--config-path',
        this.cliConfigPath,
        'login',
        '--token',
        this._ownerToken,
      ],
      {
        cwd: this.runDir,
        encoding: 'utf8',
        timeout: 20_000,
        windowsHide: true,
      },
    );
    if (loginRes.status !== 0) {
      throw new Error(
        `Isolated CLI login failed (rc=${loginRes.status}): ${this.cfg.redactor.redactText(loginRes.stderr || loginRes.stdout || '')}`,
      );
    }

    // Non-destructive publish on isolated fresh database.
    const pubRes = spawnSync(
      this.cliBin,
      [
        '--root-dir',
        this.cliRootDir,
        '--config-path',
        this.cliConfigPath,
        'publish',
        '--no-config',
        '--delete-data=never',
        '--yes=skip-login',
        '-s',
        this.stdbUrl,
        '-p',
        this.modulePath,
        this.cfg.dbName,
      ],
      {
        cwd: this.runDir,
        encoding: 'utf8',
        timeout: 120_000,
        windowsHide: true,
      },
    );
    const combined = this.cfg.redactor.redactText(`${pubRes.stdout ?? ''}\n${pubRes.stderr ?? ''}`.trim());
    if (pubRes.status !== 0) {
      throw new Error(`Module publish failed (rc=${pubRes.status}): ${combined}`);
    }
    return { publishStdoutRedacted: combined };
  }

  async stopEngine(): Promise<void> {
    await stopChildCleanly(this.proc);
    this.proc = null;
    if (this.logStream) {
      await new Promise<void>((resolve) => this.logStream!.end(resolve));
      this.logStream = null;
    }
  }

  /**
   * Stops and restarts spacetimedb-standalone.exe against the EXACT SAME persisted data dir
   * and JWT keypair with ZERO destructive publish flags.
   */
  async restartPersistentEngine(): Promise<void> {
    await this.stopEngine();
    await sleep(250);
    await this.startEngine();
  }

  createAdminClient(): StdbHttpAdminClient {
    if (!this._ownerToken) {
      throw new Error('Owner token not initialized; call bootstrapAndPublish() first');
    }
    return new StdbHttpAdminClient({
      stdbUrl: this.stdbUrl,
      dbName: this.cfg.dbName,
      ownerToken: this._ownerToken,
      redactor: this.cfg.redactor,
    });
  }
}

export class ManagedGatewayServer {
  private readonly cfg: ManagedGatewayConfig;
  private readonly repoRoot: string;
  private readonly pythonBin: string;
  private readonly logPath: string;
  private proc: ChildProcess | null = null;
  private logStream: fs.WriteStream | null = null;
  private _baseUrl = '';

  constructor(cfg: ManagedGatewayConfig) {
    this.cfg = cfg;
    this.repoRoot = path.resolve(cfg.repoRoot);
    this.pythonBin = resolveExecutablePath(cfg.pythonBin);
    this.logPath = assertPathOutsideRepo(path.resolve(cfg.logPath), 'logPath', this.repoRoot);
  }

  get baseUrl(): string {
    return this._baseUrl;
  }

  async start(): Promise<{ url: string; port: number; backend: string }> {
    fs.mkdirSync(path.dirname(this.logPath), { recursive: true });
    this.logStream = fs.createWriteStream(this.logPath, { flags: 'a' });

    const args = [
      '-m',
      'swarmarium',
      'serve',
      '--dsn',
      this.cfg.dsn,
      '--host',
      '127.0.0.1',
      '--port',
      String(this.cfg.port),
      '--quiet',
    ];
    if (this.cfg.seedTestActors) {
      args.push('--seed-test-actors');
    }

    const env: NodeJS.ProcessEnv = { ...process.env };
    if (this.cfg.ownerToken) {
      this.cfg.redactor.register(this.cfg.ownerToken, 'owner_token');
      env.SWARMARIUM_SPACETIME_TOKEN = this.cfg.ownerToken;
    }

    this.proc = spawn(this.pythonBin, args, {
      cwd: this.repoRoot,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    });

    const stderrBuf: string[] = [];
    const logStream = this.logStream;
    this.proc.stderr?.on('data', (chunk: Buffer) => {
      const redacted = this.cfg.redactor.redactText(chunk.toString('utf8'));
      stderrBuf.push(redacted);
      logStream.write(redacted);
    });

    const readiness = await new Promise<{ url: string; port: number; backend: string }>((resolve, reject) => {
      const timer = setTimeout(() => {
        reject(new Error(`Timed out waiting for swarmarium serve readiness. stderr: ${stderrBuf.join('')}`));
      }, 20_000);

      const rl = readline.createInterface({ input: this.proc!.stdout! });
      rl.on('line', (line) => {
        const redacted = this.cfg.redactor.redactText(line);
        logStream.write(`${redacted}\n`);
        try {
          const parsed = JSON.parse(line) as { status?: string; url?: string; port?: number; backend?: string };
          if (parsed.status === 'listening' && typeof parsed.url === 'string' && typeof parsed.port === 'number') {
            clearTimeout(timer);
            rl.close();
            resolve({
              url: parsed.url,
              port: parsed.port,
              backend: parsed.backend ?? 'unknown',
            });
          }
        } catch {
          // Non-JSON line; keep listening.
        }
      });

      this.proc!.once('exit', (code) => {
        clearTimeout(timer);
        rl.close();
        reject(new Error(`swarmarium serve exited prematurely with code ${code}: ${stderrBuf.join('')}`));
      });
    });

    this._baseUrl = readiness.url;
    return readiness;
  }

  async stop(): Promise<void> {
    await stopChildCleanly(this.proc);
    this.proc = null;
    if (this.logStream) {
      await new Promise<void>((resolve) => this.logStream!.end(resolve));
      this.logStream = null;
    }
  }
}
