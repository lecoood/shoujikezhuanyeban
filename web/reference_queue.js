const referenceQueue = (() => {
  const databaseName = "imprint-reference-queue";
  const leaseMs = 30000;
  const claimable = new Set(["waiting", "uploading", "unknown"]);
  let connection;

  function open() {
    if (!connection) {
      connection = new Promise((resolve, reject) => {
        const request = indexedDB.open(databaseName, 2);
        request.onupgradeneeded = (event) => {
          if (event.oldVersion === 0) {
            const items = request.result.createObjectStore("items", { keyPath: "order", autoIncrement: true });
            items.createIndex("submission", ["scope", "submissionId"], { unique: true });
            items.createIndex("scope", "scope");
            request.result.createObjectStore("leases");
          }
          request.transaction.objectStore("items").createIndex("job", ["scope", "jobId"]);
        };
        request.onsuccess = () => {
          const database = request.result;
          database.onversionchange = () => {
            database.close();
            connection = null;
          };
          resolve(database);
        };
        request.onerror = () => reject(request.error);
      }).catch((error) => {
        connection = null;
        throw error;
      });
    }
    return connection;
  }

  function result(request) {
    return new Promise((resolve, reject) => {
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  async function transaction(mode, operation) {
    const database = await open();
    const tx = database.transaction(["items", "leases"], mode);
    const completed = new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error || new Error("参考图队列存储操作已取消。"));
    });
    // A failed request can abort before the operation finishes handling its error.
    completed.catch(() => {});
    try {
      const value = await operation(tx.objectStore("items"), tx.objectStore("leases"));
      await completed;
      return value;
    } catch (error) {
      try { tx.abort(); } catch { /* Transaction was already closed. */ }
      await completed.catch(() => {});
      throw error;
    }
  }

  function getItem(items, scope, id) {
    return result(items.index("submission").get([scope, id]));
  }

  function activeLease(lease) {
    return lease && lease.until > Date.now();
  }

  function ownedLease(lease, id, owner) {
    return activeLease(lease) && lease.id === id && lease.owner === owner;
  }

  function storedRecord(scope, record, old) {
    // Keep only data used for recovery. Object URLs and UI state belong to the tab.
    const { submissionId, name, file, artworkId, options, status, message, jobId, jobStatus, jobStage } = record;
    const { jobFailureCode, jobArtworkId, jobProviderLimited, retrySubmissionId } = record;
    return {
      ...(old ? { order: old.order } : {}),
      scope, submissionId, name, file, artworkId, options, status, message, jobId, jobStatus, jobStage,
      jobFailureCode, jobArtworkId, jobProviderLimited, retrySubmissionId,
    };
  }

  function load(scope) {
    return transaction("readonly", (items) => result(items.index("scope").getAll(scope)));
  }

  function saveMany(scope, records) {
    return transaction("readwrite", async (items, leases) => {
      const lease = await result(leases.get(scope));
      if (activeLease(lease) && records.some((record) => record.submissionId === lease.id)) {
        throw new Error("此参考图正在另一个页面提交，请稍后再试。");
      }
      for (const record of records) {
        const old = await getItem(items, scope, record.submissionId);
        await result(items.put(storedRecord(scope, record, old)));
      }
    });
  }

  function remove(scope, id) {
    return transaction("readwrite", async (items, leases) => {
      const lease = await result(leases.get(scope));
      if (activeLease(lease) && lease.id === id) return false;
      const old = await getItem(items, scope, id);
      if (old) await result(items.delete(old.order));
      return true;
    });
  }

  function schedule(scope, ids, options, replaceConfirmation = "") {
    return transaction("readwrite", async (items, leases) => {
      const lease = await result(leases.get(scope));
      for (const id of ids) {
        const record = await getItem(items, scope, id);
        const replaceWaiting = replaceConfirmation && record?.status === "waiting" &&
          record.options?.confirmation_id === replaceConfirmation;
        if (!record || (!["ready", "unreceived"].includes(record.status) && !replaceWaiting) ||
            (activeLease(lease) && lease.id === id)) {
          throw new Error("参考图队列已经变化，请刷新并重新确认。");
        }
        await result(items.put({ ...record, options, status: "waiting", message: "" }));
      }
    });
  }

  function scheduleRetry(scope, id, jobId, retryId) {
    return transaction("readwrite", async (items) => {
      const original = await getItem(items, scope, id);
      if (original?.status !== "accepted" || original.jobId !== jobId ||
          !original.options?.profile_id || !(original.file || original.artworkId)) return "missing";
      if (original.retrySubmissionId) return "scheduled";
      const { name, file, artworkId, options } = original;
      await result(items.add(storedRecord(scope, {
        submissionId: retryId, name, file, artworkId,
        options: options.confirmation_id ? { ...options, retry_of: id } : options, status: "waiting",
      })));
      await result(items.put({ ...original, retrySubmissionId: retryId }));
      return "created";
    });
  }

  function claim(scope, id, owner) {
    return transaction("readwrite", async (items, leases) => {
      if (activeLease(await result(leases.get(scope)))) return null;
      const record = await getItem(items, scope, id);
      if (!claimable.has(record?.status)) return null;
      await result(leases.put({ id, owner, until: Date.now() + leaseMs }, scope));
      return record;
    });
  }

  function renew(scope, id, owner) {
    return transaction("readwrite", async (_items, leases) => {
      const lease = await result(leases.get(scope));
      if (!ownedLease(lease, id, owner)) return false;
      await result(leases.put({ ...lease, until: Date.now() + leaseMs }, scope));
      return true;
    });
  }

  function saveClaimed(scope, record, owner, keepLease = false) {
    return transaction("readwrite", async (items, leases) => {
      const lease = await result(leases.get(scope));
      if (!ownedLease(lease, record.submissionId, owner)) return false;
      const old = await getItem(items, scope, record.submissionId);
      if (!old) return false;
      await result(items.put(storedRecord(scope, record, old)));
      if (!keepLease) await result(leases.delete(scope));
      return true;
    });
  }

  function release(scope, id, owner) {
    return transaction("readwrite", async (_items, leases) => {
      const lease = await result(leases.get(scope));
      if (!ownedLease(lease, id, owner)) return false;
      await result(leases.delete(scope));
      return true;
    });
  }

  function jobFields(job) {
    return {
      jobStatus: job.status, jobStage: job.stage, message: job.message || "",
      jobFailureCode: job.failure_code, jobArtworkId: job.artwork_id,
      jobProviderLimited: job.retryable_provider_limit,
    };
  }

  function rememberJobs(scope, jobs) {
    return transaction("readwrite", async (items) => {
      for (const job of jobs) {
        if (!job.job_id) continue;
        const records = await result(items.index("job").getAll([scope, job.job_id]));
        for (const record of records) {
          if (record.status !== "accepted") continue;
          if (record.jobStatus && record.jobStatus !== job.status && !["queued", "running"].includes(record.jobStatus)) continue;
          const fields = jobFields(job);
          if (Object.entries(fields).every(([key, value]) => record[key] === value)) continue;
          await result(items.put({ ...record, ...fields }));
        }
      }
    });
  }

  return { load, saveMany, remove, schedule, scheduleRetry, claim, renew, saveClaimed, release, jobFields, rememberJobs };
})();
