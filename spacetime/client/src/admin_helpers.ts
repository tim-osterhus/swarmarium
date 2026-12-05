import { StdbHttpAdminClient, type GatewayProcedureEnvelope } from './http_client.js';
import { sha256Hex } from './redact.js';

export interface DefaultActorSpec {
  actor_id: string;
  display_name: string;
  permissions: string[];
  token: string;
}

export const DEFAULT_TEST_ACTORS: readonly DefaultActorSpec[] = [
  {
    actor_id: 'creator-1',
    display_name: 'Creator 1',
    permissions: ['work:create', 'work:read'],
    token: 'swarm-test-creator-1',
  },
  {
    actor_id: 'worker-a',
    display_name: 'Worker A',
    permissions: ['work:claim', 'work:read', 'work:submit'],
    token: 'swarm-test-worker-a',
  },
  {
    actor_id: 'worker-b',
    display_name: 'Worker B',
    permissions: ['work:claim', 'work:read', 'work:submit'],
    token: 'swarm-test-worker-b',
  },
  {
    actor_id: 'reviewer-1',
    display_name: 'Reviewer 1',
    permissions: ['work:read', 'work:review'],
    token: 'swarm-test-reviewer-1',
  },
  {
    actor_id: 'dual-1',
    display_name: 'Dual Worker/Reviewer 1',
    permissions: ['work:claim', 'work:read', 'work:review', 'work:submit'],
    token: 'swarm-test-dual-1',
  },
  {
    actor_id: 'reader-1',
    display_name: 'Reader 1',
    permissions: ['work:read'],
    token: 'swarm-test-reader-1',
  },
];

function assertOk(op: string, env: GatewayProcedureEnvelope): Record<string, unknown> {
  if (env.status < 200 || env.status >= 300) {
    throw new Error(`Admin op ${op} failed with status ${env.status}: ${JSON.stringify(env.body)}`);
  }
  return env.body;
}

export class SwarmariumAdminHelper {
  constructor(private readonly admin: StdbHttpAdminClient) {}

  async healthCheck(): Promise<{ status: string; backend: string; server_time_ms: number }> {
    const body = assertOk('health_check', await this.admin.callGateway('health_check', '', {}));
    return body as { status: string; backend: string; server_time_ms: number };
  }

  async seedDefaultActors(overwrite = false): Promise<void> {
    const actors = DEFAULT_TEST_ACTORS.map((a) => ({
      actor_id: a.actor_id,
      display_name: a.display_name,
      token_hash: sha256Hex(a.token),
      permissions: a.permissions,
      active: true,
    }));
    assertOk('admin_seed_actors', await this.admin.callGateway('admin_seed_actors', '', { actors, overwrite }));
  }

  async upsertActor(params: {
    actorId: string;
    displayName: string;
    rawToken: string;
    permissions: string[];
    active?: boolean;
  }): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_upsert_actor',
      await this.admin.callGateway('admin_upsert_actor', '', {
        actor_id: params.actorId,
        display_name: params.displayName,
        token_hash: sha256Hex(params.rawToken),
        permissions: params.permissions,
        active: params.active ?? true,
      }),
    );
  }

  async setActorPermissions(actorId: string, permissions: string[]): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_set_actor_permissions',
      await this.admin.callGateway('admin_set_actor_permissions', '', {
        actor_id: actorId,
        permissions,
      }),
    );
  }

  async revokeActorPermission(actorId: string, permission: string): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_revoke_actor_permission',
      await this.admin.callGateway('admin_revoke_actor_permission', '', {
        actor_id: actorId,
        permission,
      }),
    );
  }

  async setActorActive(actorId: string, active: boolean): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_set_actor_active',
      await this.admin.callGateway('admin_set_actor_active', '', {
        actor_id: actorId,
        active,
      }),
    );
  }

  async bindIdentity(identityHex: string, actorId: string): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_bind_identity',
      await this.admin.callGateway('admin_bind_identity', '', {
        identity_hex: identityHex,
        actor_id: actorId,
      }),
    );
  }

  async unbindIdentity(identityHex: string): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_unbind_identity',
      await this.admin.callGateway('admin_unbind_identity', '', {
        identity_hex: identityHex,
      }),
    );
  }

  async listIdentityBindings(actorId?: string): Promise<Record<string, unknown>> {
    return assertOk(
      'admin_list_identity_bindings',
      await this.admin.callGateway('admin_list_identity_bindings', '', actorId ? { actor_id: actorId } : {}),
    );
  }
}
