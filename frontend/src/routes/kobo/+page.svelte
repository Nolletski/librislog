<script lang="ts">
	import { onMount } from 'svelte';
	import { api } from '#lib/api.js';
	import { _ } from '#lib/i18n/index.js';
	import { toasts } from '#lib/toasts.js';
	import { BookMarked, RefreshCw, Trash2 } from '@lucide/svelte';
	import type { CalibreWebKoboShelfBook } from '#lib/types.js';

	let books = $state<CalibreWebKoboShelfBook[]>([]);
	let loading = $state(true);
	let loadError = $state(false);
	let notReadyMessage = $state<string | null>(null);
	let removingIds = $state<number[]>([]);

	async function loadBooks() {
		loading = true;
		loadError = false;
		try {
			const result = await api.calibreWeb.koboShelfBooks();
			books = result.books;
			notReadyMessage = result.ready ? null : (result.message ?? $_('kobo.notReadyTitle'));
		} catch (error) {
			loadError = true;
			toasts.add(error instanceof Error ? error.message : $_('kobo.loadError'), 'error');
		} finally {
			loading = false;
		}
	}

	async function removeBook(book: CalibreWebKoboShelfBook) {
		if (removingIds.includes(book.calibre_book_id)) return;
		const confirmed = window.confirm($_('kobo.removeConfirm', { values: { title: book.title } }));
		if (!confirmed) return;

		removingIds = [...removingIds, book.calibre_book_id];
		try {
			await api.calibreWeb.removeKoboShelfBook(book.calibre_book_id);
			books = books.filter((item) => item.calibre_book_id !== book.calibre_book_id);
			toasts.add($_('kobo.removed'), 'success');
		} catch (error) {
			toasts.add(error instanceof Error ? error.message : $_('kobo.loadError'), 'error');
		} finally {
			removingIds = removingIds.filter((id) => id !== book.calibre_book_id);
		}
	}

	onMount(() => {
		void loadBooks();
	});
</script>

<svelte:head>
	<title>{$_('app.title')} - {$_('nav.kobo')}</title>
</svelte:head>

<section class="space-y-6">
	<div class="flex flex-wrap items-start justify-between gap-4">
		<div>
			<div class="flex items-center gap-2">
				<BookMarked class="w-6 h-6 text-primary" />
				<h1 class="text-2xl font-bold">{$_('kobo.title')}</h1>
			</div>
			<p class="text-base-content/60 mt-1">{$_('kobo.subtitle')}</p>
			{#if !loading && !loadError && !notReadyMessage}
				<p class="text-sm text-base-content/60 mt-2">{$_('kobo.bookCount', { values: { count: books.length } })}</p>
			{/if}
		</div>
		<button class="btn btn-ghost btn-sm" type="button" onclick={() => void loadBooks()} disabled={loading}>
			<RefreshCw class="w-4 h-4" />
			{$_('common.refresh')}
		</button>
	</div>

	{#if loading}
		<div class="flex justify-center py-16">
			<span class="loading loading-spinner loading-lg" aria-label={$_('common.loading')}></span>
		</div>
	{:else if loadError}
		<div class="rounded-2xl border border-base-300 bg-base-100 p-8 text-center space-y-3">
			<p class="font-medium">{$_('kobo.loadError')}</p>
			<button class="btn btn-primary btn-sm" type="button" onclick={() => void loadBooks()}>{$_('kobo.retry')}</button>
		</div>
	{:else if notReadyMessage}
		<div class="rounded-2xl border border-base-300 bg-base-100 p-6 space-y-2">
			<h2 class="font-semibold">{$_('kobo.notReadyTitle')}</h2>
			<p class="text-sm text-base-content/70">{notReadyMessage}</p>
		</div>
	{:else if books.length === 0}
		<div class="rounded-2xl border border-base-300 bg-base-100 p-10 text-center space-y-3">
			<BookMarked class="w-10 h-10 mx-auto text-base-content/40" />
			<h2 class="text-lg font-semibold">{$_('kobo.emptyTitle')}</h2>
			<p class="text-sm text-base-content/60">{$_('kobo.emptyDescription')}</p>
			<a class="btn btn-primary btn-sm mt-2" href="/library">{$_('nav.library')}</a>
		</div>
	{:else}
		<div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5 gap-4">
			{#each books as book (book.calibre_book_id)}
				<article class="card bg-base-100 border border-base-300 overflow-hidden">
					<div class="aspect-[2/3] bg-base-200 flex items-center justify-center overflow-hidden">
						{#if book.cover_url}
							<img src={book.cover_url} alt={$_('kobo.coverAlt', { values: { title: book.title } })} class="w-full h-full object-cover" loading="lazy" />
						{:else}
							<BookMarked class="w-10 h-10 text-base-content/30" />
						{/if}
					</div>
					<div class="card-body p-3 gap-2">
						<div class="min-h-16">
							{#if book.librislog_book_id}
								<a class="font-semibold text-sm line-clamp-2 hover:underline" href="/library?bookId={book.librislog_book_id}">{book.title}</a>
							{:else}
							<p class="font-semibold text-sm line-clamp-2">{book.title}</p>
						{/if}
							<p class="text-xs text-base-content/60 line-clamp-2 mt-1">{book.authors.length ? book.authors.join(', ') : $_('kobo.unknownAuthor')}</p>
							{#if !book.librislog_book_id}
								<p class="text-[11px] text-base-content/40 mt-1">{$_('kobo.unlinked')}</p>
							{/if}
						</div>
						<button
							class="btn btn-outline btn-error btn-xs w-full"
							type="button"
							disabled={removingIds.includes(book.calibre_book_id)}
							onclick={() => void removeBook(book)}
						>
							{#if removingIds.includes(book.calibre_book_id)}
								<span class="loading loading-spinner loading-xs"></span>
								{$_('kobo.removing')}
							{:else}
								<Trash2 class="w-3.5 h-3.5" />
								{$_('kobo.remove')}
							{/if}
						</button>
					</div>
				</article>
			{/each}
		</div>
	{/if}
</section>
