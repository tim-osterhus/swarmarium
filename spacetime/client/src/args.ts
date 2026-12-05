export interface ParsedCliArgs {
  flags: Map<string, string | boolean>;
  positionals: string[];
}

export function parseCliArgs(argv: readonly string[]): ParsedCliArgs {
  const flags = new Map<string, string | boolean>();
  const positionals: string[] = [];

  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i]!;
    if (token === '--') {
      positionals.push(...argv.slice(i + 1));
      break;
    }
    if (token.startsWith('--')) {
      const eqIdx = token.indexOf('=');
      if (eqIdx !== -1) {
        const name = token.slice(2, eqIdx);
        const val = token.slice(eqIdx + 1);
        flags.set(name, val);
      } else {
        const name = token.slice(2);
        const next = argv[i + 1];
        if (next !== undefined && !next.startsWith('--')) {
          flags.set(name, next);
          i += 1;
        } else {
          flags.set(name, true);
        }
      }
    } else {
      positionals.push(token);
    }
  }

  return { flags, positionals };
}

export function getStringFlag(args: ParsedCliArgs, name: string, fallback?: string): string | undefined {
  const val = args.flags.get(name);
  if (typeof val === 'string') {
    return val;
  }
  return fallback;
}

export function getRequiredStringFlag(args: ParsedCliArgs, name: string): string {
  const val = getStringFlag(args, name);
  if (!val) {
    throw new Error(`Missing required CLI option --${name}`);
  }
  return val;
}

export function getIntFlag(args: ParsedCliArgs, name: string, fallback: number): number {
  const raw = getStringFlag(args, name);
  if (raw === undefined) {
    return fallback;
  }
  const parsed = Number.parseInt(raw, 10);
  if (!Number.isFinite(parsed) || String(parsed) !== raw.trim()) {
    throw new Error(`CLI option --${name} must be an integer (got ${raw})`);
  }
  return parsed;
}

export function getBoolFlag(args: ParsedCliArgs, name: string, fallback = false): boolean {
  const val = args.flags.get(name);
  if (val === undefined) {
    return fallback;
  }
  if (typeof val === 'boolean') {
    return val;
  }
  const lower = val.trim().toLowerCase();
  if (lower === 'true' || lower === '1' || lower === 'yes') {
    return true;
  }
  if (lower === 'false' || lower === '0' || lower === 'no') {
    return false;
  }
  throw new Error(`CLI option --${name} must be a boolean (got ${val})`);
}
