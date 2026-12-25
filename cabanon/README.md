# bgremove as a Cabanon app

The same web page and server as standalone, in a container that Cabanon
starts, signs people in to, and shows in its shell
([proxied frontend](https://github.com/lib-fr/Cabanon/blob/main/docs/app-creators/manifest-v2.md)).

- **Private:** pictures are processed in memory and never stored. The three
  models (`u2net`, `isnet-general-use`, `u2net_human_seg`) are in the image,
  so nothing is downloaded when it runs.
- **Language:** follows the person's language in Cabanon, unless they chose
  one on the page.
- **For anyone:** the same page is at `https://bgremove.{instance}/public/`,
  where the app's address leads people who are not signed in, without an
  account: 50 pictures an hour and 200 a week for each visitor, by
  default; an admin changes both in the app's configuration. Visitors are
  told apart by a code Cabanon makes from their address, kept a week with the
  time of each picture. People behind one address share its quota. People
  signed in have none, and a place in the queue that visitors cannot fill.
  Needs Cabanon with ADR 0109.
- **Limits:** one picture at a time, 3 GB of memory, 2 CPUs. Alpha matting
  needs the most: it reduces pictures to 2 megapixels; without it they keep
  their size up to 16.

## Install or update

Build the image and load it on the server, as root there:

```sh
nix build .#cabanon-image -o cabanon-image.tar
scp cabanon-image.tar root@SERVER:/tmp/
ssh root@SERVER cabanon-podman load -i /tmp/cabanon-image.tar
```

Copy this directory to the server as a package, then install or update it as
an admin in **Applications**. `scripts/bump-version.sh` keeps the versions
here and in the image in step with the rest.
