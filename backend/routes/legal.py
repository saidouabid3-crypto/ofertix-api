"""Public legal pages for the Alvenook app.

Spanish is the primary text. An English version follows on the same page.
These routes are HTML, not the JSON API envelope.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["Legal"])

CONTACT = "ofertix.app.help@gmail.com"

_PAGE = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} · Alvenook</title>
  <style>
    body {{ margin: 0; font-family: Georgia, "Iowan Old Style", serif; color: #1c1917; background: #faf7f2; }}
    main {{ max-width: 42rem; margin: 0 auto; padding: 2rem 1.25rem 3rem; line-height: 1.55; }}
    h1 {{ font-size: 1.8rem; line-height: 1.2; margin-bottom: 0.25rem; }}
    h2 {{ font-size: 1.15rem; margin-top: 1.75rem; }}
    a {{ color: #9a3412; }}
    .lang {{ margin-top: 2.5rem; padding-top: 1.5rem; border-top: 1px solid #e7e0d6; }}
    footer {{ margin-top: 2rem; font-size: 0.95rem; }}
  </style>
</head>
<body>
  <main>
    {body}
    <footer><a href="/privacy">Privacidad</a> · <a href="/terms">Términos</a> · <a href="/delete-account">Eliminar cuenta</a></footer>
  </main>
</body>
</html>
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=title, body=body))


@router.get("/privacy", response_class=HTMLResponse)
async def privacy() -> HTMLResponse:
    return _page(
        "Política de privacidad",
        f"""
    <h1>Política de privacidad</h1>
    <p>La página canónica de esta política es <a href="https://alvenook.com/privacidad/">https://alvenook.com/privacidad/</a>. La página canónica para borrar la cuenta es <a href="https://alvenook.com/eliminar-cuenta/">https://alvenook.com/eliminar-cuenta/</a>.</p>
    <p>Alvenook es una aplicación de ofertas y comparación de precios. Esta API guarda la cuenta. El contacto es <a href="mailto:{CONTACT}">{CONTACT}</a>. Estas páginas no piden un nombre legal ni una dirección postal.</p>
    <h2>Cuenta y datos que guardamos</h2>
    <ul>
      <li>Firebase Authentication: el correo y el identificador de la cuenta.</li>
      <li>Firestore: el perfil (nombre visible, usuario, bio, país y ciudad si los escribes), favoritos, lista de seguimiento, alertas de precio, avisos, anuncios del mercado, reels, mensajes, seguimientos, bloqueos, reseñas, ofertas y cupones que publicas, y el registro de uso de la IA.</li>
      <li>Cloudinary: las fotos de los anuncios, el vídeo de los reels y la foto de perfil.</li>
      <li>El token de notificaciones del dispositivo (FCM), en el perfil. Los avisos push también pueden salir por OneSignal, dirigido a tu identificador de Firebase.</li>
    </ul>
    <h2>Cámara, voz y ubicación</h2>
    <p>La cámara o la galería sirven para buscar un producto con una foto, escanear un código, subir fotos de un anuncio, un vídeo de un reel o la foto de perfil. La foto de la búsqueda visual se envía al proveedor de IA y no se guarda en Firestore ni en Cloudinary. La búsqueda por voz no envía ni guarda el audio en esta API: la consulta llega como texto. Si buscas ofertas cerca, la app envía una ubicación solo para esa búsqueda. No guardamos un historial de tu posición. Si publicas una oferta local, guardamos las coordenadas de esa oferta.</p>
    <h2>IA</h2>
    <p>Las preguntas, la búsqueda con IA y la foto de la búsqueda visual se envían al proveedor de IA configurado (Gemini, Groq u OpenAI) para generar la respuesta. Guardamos un registro de uso con tu identificador, el recuento y la fecha, y el texto del análisis si lo pides.</p>
    <h2>Analítica, fallos y publicidad</h2>
    <p>La app usa Firebase Analytics y Firebase Crashlytics. Esos informes van a Google y no son documentos de tu cuenta en Firestore. Esta API también guarda eventos anónimos (ver un producto, abrir un enlace) sin tu identificador. Esta API no recoge ni guarda el identificador de publicidad del dispositivo (advertising ID).</p>
    <h2>Banners y enlaces de afiliado</h2>
    <p>Los banners patrocinados los sirve esta API según la colocación y el país, no según un identificador de publicidad. El catálogo muestra enlaces de afiliado, entre ellos impact.com, Amazon y otras redes. Si abres un enlace, la tienda puede saber que llegaste desde Alvenook y Alvenook puede recibir una comisión. El precio que pagas es el de la tienda. No vendemos tus datos de cuenta.</p>
    <h2>Copia de tus datos</h2>
    <p>Con la sesión iniciada, <code>GET /api/account/export</code> devuelve un JSON con los datos de la cuenta que guardamos. El token de notificaciones no va en esa copia.</p>
    <h2>Eliminar la cuenta y qué se conserva</h2>
    <p>En la app, abre el perfil y elige <strong>Eliminar cuenta</strong> (Delete account). Eso llama a <code>POST /api/account/delete</code>. También puedes escribir a <a href="mailto:{CONTACT}">{CONTACT}</a> desde el correo de la cuenta. Los pasos están en <a href="/delete-account">/delete-account</a>.</p>
    <p>La eliminación borra el usuario de Firebase Authentication, el perfil y el token push, favoritos, seguimiento, alertas, avisos, anuncios y sus imágenes en Cloudinary, reels y su vídeo, tus mensajes, los hilos en los que no queda otra persona, el registro de IA, seguimientos, bloqueos, reseñas, informes, votos y el contenido que publicaste. Si la otra persona debe conservar el hilo, se borran tus mensajes y tu identidad pasa a mostrarse como «Cuenta eliminada».</p>
    <p>No se borra el catálogo público, los banners patrocinados, los eventos anónimos sin identificador, ni los informes de Firebase Analytics y Crashlytics que ya estén en Google. No se cancela un pedido hecho en una tienda, ni los registros que guarden impact.com, Amazon u otra red de afiliados. Una copia de seguridad ya escrita, si el operador tiene activado ese trabajo, no se reescribe con esta eliminación. Si Cloudinary o el envío push no responden, la cuenta igual se cierra y la respuesta lo indica. Si Firestore no termina, la sesión sigue activa y puedes volver a intentarlo: repetir la eliminación es seguro.</p>
    <h2>Contacto</h2>
    <p><a href="mailto:{CONTACT}">{CONTACT}</a></p>
    <section class="lang" lang="en">
      <h2>Privacy policy</h2>
      <p>The canonical page for this policy is <a href="https://alvenook.com/privacidad/">https://alvenook.com/privacidad/</a>. The canonical page for account deletion is <a href="https://alvenook.com/eliminar-cuenta/">https://alvenook.com/eliminar-cuenta/</a>. Contact <a href="mailto:{CONTACT}">{CONTACT}</a>. These pages do not ask for a legal name or a postal address.</p>
      <p>Alvenook is a deals and price-comparison app. Firebase Authentication holds the account email and id. Firestore holds the profile (display name, username, bio, country, and city if you enter them), favourites, watchlist, price alerts, notifications, marketplace listings, reels, messages, follows, blocks, reviews, deals and coupons you publish, and AI usage logs. Listing photos, reel video, and the profile photo are stored on Cloudinary. The device push token (FCM) is stored on the profile. Push alerts can also be sent with OneSignal, addressed by the Firebase id.</p>
      <p>The camera or photo library is used for visual search, barcode scan, listing photos, a reel video, or the profile photo. A visual-search photo is sent to the AI provider and is not stored in Firestore or Cloudinary. Voice search does not upload or store audio on this API; the query arrives as text. A nearby-deals search sends a location for that request only. We do not keep a location history. A local offer you publish stores that offer's coordinates.</p>
      <p>Questions, AI search, and the visual-search photo are sent to the configured AI provider (Gemini, Groq, or OpenAI) to produce the answer. We store a usage log with your id, the count, and the time, plus the analysis text when you ask for one.</p>
      <p>The app uses Firebase Analytics and Firebase Crashlytics. Those reports go to Google and are not account documents in Firestore. This API also stores anonymous events (a product view, an opened link) without your id. This API does not collect or store the device advertising ID. Sponsored banners are served by this API for a placement and country, not from an advertising ID. The catalog shows affiliate links, including impact.com, Amazon, and other networks. If you open a link, the store may know you came from Alvenook, and Alvenook may earn a commission. You pay the store's price. We do not sell account data.</p>
      <p>While signed in, <code>GET /api/account/export</code> returns a JSON copy of the account data we store. The push token is left out of that copy.</p>
      <p>In the app, open the profile and choose <strong>Delete account</strong> (Eliminar cuenta). That calls <code>POST /api/account/delete</code>. You can also email <a href="mailto:{CONTACT}">{CONTACT}</a> from the account email. See <a href="/delete-account">/delete-account</a>.</p>
      <p>Deletion removes the Firebase Authentication user, the profile and push token, favourites, watchlist, price alerts, notifications, listings and their Cloudinary images, reels and their video, your messages, threads with no other person left, AI logs, follows, blocks, reviews, reports, votes, and content you published. If the other person must keep the thread, your messages are deleted and your identity is shown as “Cuenta eliminada”.</p>
      <p>We keep the public catalog, sponsored banners, anonymous events that have no account id, and Firebase Analytics and Crashlytics reports already held by Google. Deletion does not cancel an order placed at a store, or records kept by impact.com, Amazon, or another affiliate network. An existing backup file, if that job is enabled, is not rewritten by this deletion. If Cloudinary or push delivery does not answer, the account is still closed and the response says so. If Firestore does not finish, you stay signed in and can try again. Repeating deletion is safe.</p>
    </section>
        """,
    )


@router.get("/terms", response_class=HTMLResponse)
async def terms() -> HTMLResponse:
    return _page(
        "Términos de uso",
        f"""
    <h1>Términos de uso</h1>
    <p>Alvenook muestra ofertas y compara precios. Los precios, el stock y las condiciones los fija cada tienda y pueden cambiar después de que los veas en la app. Comprueba el precio final en la tienda antes de comprar.</p>
    <h2>Enlaces de afiliado</h2>
    <p>Algunos enlaces son de afiliado (impact.com, Amazon y otros). Alvenook puede recibir una comisión si compras a través de ellos. Eso no aumenta el precio que te cobra la tienda.</p>
    <h2>Cuenta</h2>
    <p>El inicio de sesión usa Firebase Authentication. Favoritos, alertas y el token de notificaciones del dispositivo se guardan para tu cuenta en Firestore. Eres responsable de la actividad de tu cuenta.</p>
    <h2>Uso aceptable</h2>
    <p>No uses Alvenook para publicar ofertas falsas, suplantar a otra persona ni interferir con el servicio.</p>
    <h2>Contacto</h2>
    <p><a href="mailto:{CONTACT}">{CONTACT}</a></p>
    <section class="lang" lang="en">
      <h2>Terms of use</h2>
      <p>Alvenook shows deals and compares prices. Stores set the price, stock, and conditions, and those can change after you see them in the app. Check the final price in the store before you buy.</p>
      <p>Some links are affiliate links (impact.com, Amazon, and others). Alvenook may earn a commission if you buy through them. That does not raise the price the store charges you.</p>
      <p>Sign-in uses Firebase Authentication. Favourites, alerts, and the device push token are stored for your account in Firestore. You are responsible for activity on your account. Do not post fake deals, impersonate someone, or interfere with the service.</p>
      <p>Contact: <a href="mailto:{CONTACT}">{CONTACT}</a></p>
    </section>
        """,
    )


@router.get("/delete-account", response_class=HTMLResponse)
async def delete_account() -> HTMLResponse:
    return _page(
        "Eliminar cuenta",
        f"""
    <h1>Eliminar cuenta</h1>
    <p>La página canónica es <a href="https://alvenook.com/eliminar-cuenta/">https://alvenook.com/eliminar-cuenta/</a>. La política de privacidad canónica es <a href="https://alvenook.com/privacidad/">https://alvenook.com/privacidad/</a>.</p>
    <p>Puedes borrar tu cuenta de Alvenook de estas dos formas:</p>
    <ol>
      <li>En la app, abre el perfil y elige <strong>Eliminar cuenta</strong> (Delete account). Esa acción llama a <code>POST /api/account/delete</code> con tu sesión de Firebase Authentication.</li>
      <li>O escribe a <a href="mailto:{CONTACT}">{CONTACT}</a> desde el correo de la cuenta y pide la eliminación. Indica el correo con el que inicias sesión.</li>
    </ol>
    <h2>Qué se borra</h2>
    <ul>
      <li>El usuario de Firebase Authentication y el documento de perfil en Firestore, incluido el token de notificaciones (FCM). Si OneSignal está configurado, también se pide borrar el usuario push con ese identificador.</li>
      <li>Favoritos, lista de seguimiento, alertas de precio y avisos.</li>
      <li>Anuncios del mercado y sus imágenes en Cloudinary. Reels y su vídeo en Cloudinary. La foto de perfil en Cloudinary.</li>
      <li>Tus mensajes de chat. Si la otra persona debe conservar el hilo, el hilo sigue y tu nombre pasa a «Cuenta eliminada». Si no queda otra persona, se borra el hilo.</li>
      <li>Registros de uso de la IA y análisis guardados. El proveedor de IA (Gemini, Groq u OpenAI) puede conservar sus propios registros de la petición. Seguimientos, bloqueos, reseñas, informes, votos, cupones, ofertas locales y ofertas cercanas que publicaste.</li>
    </ul>
    <h2>Qué se conserva</h2>
    <ul>
      <li>Los mensajes de la otra persona en un hilo compartido.</li>
      <li>El catálogo público y los banners patrocinados que sirve esta API.</li>
      <li>Eventos anónimos sin identificador de cuenta. Informes de Firebase Analytics y Firebase Crashlytics que ya estén en Google. Esta API no guarda el identificador de publicidad (advertising ID), ni el audio de la voz, ni un historial de ubicación. La cámara no deja una copia aparte de la foto de búsqueda visual.</li>
      <li>Pedidos ya hechos en una tienda, y los registros de impact.com, Amazon u otra red de afiliado. Una copia de seguridad ya escrita no se reescribe.</li>
    </ul>
    <p>Si el borrado se corta, vuelve a elegir Eliminar cuenta. Repetirlo es seguro. No cancela un pedido que ya hayas hecho en una tienda. Una copia JSON de los datos está en <code>GET /api/account/export</code> mientras la sesión siga activa.</p>
    <h2>Contacto</h2>
    <p><a href="mailto:{CONTACT}">{CONTACT}</a></p>
    <section class="lang" lang="en">
      <h2>Delete account</h2>
      <p>The canonical page is <a href="https://alvenook.com/eliminar-cuenta/">https://alvenook.com/eliminar-cuenta/</a>. The canonical privacy policy is <a href="https://alvenook.com/privacidad/">https://alvenook.com/privacidad/</a>.</p>
      <p>You can delete your Alvenook account in either of these ways:</p>
      <ol>
        <li>In the app, open the profile and choose <strong>Delete account</strong> (Eliminar cuenta). That calls <code>POST /api/account/delete</code> with your Firebase Authentication session.</li>
        <li>Or email <a href="mailto:{CONTACT}">{CONTACT}</a> from the account email and ask us to delete it. Include the email you use to sign in.</li>
      </ol>
      <h2>What is removed</h2>
      <ul>
        <li>The Firebase Authentication user and the Firestore profile, including the push token (FCM). When OneSignal is configured, the push user for that id is deleted too.</li>
        <li>Favourites, watchlist, price alerts, and notifications.</li>
        <li>Marketplace listings and their Cloudinary images. Reels and their Cloudinary video. The profile photo on Cloudinary.</li>
        <li>Your chat messages. If the other person must keep the thread, the thread stays and your name becomes “Cuenta eliminada”. If nobody else remains, the thread is deleted.</li>
        <li>AI usage logs and saved analyses. The AI provider (Gemini, Groq, or OpenAI) may keep its own copy of a request. Follows, blocks, reviews, reports, votes, coupons, local offers, and nearby offers you published.</li>
      </ul>
      <h2>What is kept</h2>
      <ul>
        <li>The other person's messages in a shared thread.</li>
        <li>The public catalog and the sponsored banners this API serves.</li>
        <li>Anonymous events with no account id. Firebase Analytics and Firebase Crashlytics reports already held by Google. This API does not store the advertising ID, voice audio, or a location history. The camera does not leave a separate copy of a visual-search photo.</li>
        <li>Orders already placed at a store, and records kept by impact.com, Amazon, or another affiliate network. An existing backup file is not rewritten.</li>
      </ul>
      <p>If deletion stops halfway, choose Delete account again. Repeating it is safe. It does not cancel an order you already placed with a store. A JSON copy of the data is available from <code>GET /api/account/export</code> while the session is still active.</p>
      <p>Contact: <a href="mailto:{CONTACT}">{CONTACT}</a></p>
    </section>
        """,
    )
